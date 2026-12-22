use crate::config::DesktopConfig;
use anyhow::{Context, Result};
use encoding_rs::GBK;
use serde::Deserialize;
use std::io::{BufRead, BufReader, Read};
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::thread;
use std::time::{Duration, Instant};

#[cfg(windows)]
use std::os::windows::process::CommandExt;
#[cfg(windows)]
use windows::core::PCWSTR;
#[cfg(windows)]
use windows::Win32::Foundation::{CloseHandle, HANDLE};
#[cfg(windows)]
use windows::Win32::System::JobObjects::{
    AssignProcessToJobObject, CreateJobObjectW, JobObjectExtendedLimitInformation,
    SetInformationJobObject, JOBOBJECT_EXTENDED_LIMIT_INFORMATION, JOB_OBJECT_LIMIT_BREAKAWAY_OK,
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE,
};
#[cfg(windows)]
use windows::Win32::System::Threading::{OpenProcess, PROCESS_SET_QUOTA, PROCESS_TERMINATE};

#[derive(Debug, Deserialize)]
struct HealthStatus {
    api_version: u32,
    capabilities: Capabilities,
}

#[derive(Debug, Deserialize)]
struct Capabilities {
    spa: bool,
}

pub type LogSink = Arc<dyn Fn(String) + Send + Sync>;

pub struct Backend {
    child: Option<Child>,
    #[cfg(windows)]
    job: Option<HANDLE>,
}

unsafe impl Send for Backend {}

impl Backend {
    pub fn external() -> Self {
        Self {
            child: None,
            #[cfg(windows)]
            job: None,
        }
    }

    pub fn started_by_shell(&self) -> bool {
        self.child.is_some()
    }

    pub fn shutdown(&mut self) {
        #[cfg(windows)]
        if let Some(job) = self.job.take() {
            unsafe {
                let _ = CloseHandle(job);
            }
        }
        if let Some(mut child) = self.child.take() {
            let _ = child.kill();
            let _ = child.wait();
        }
    }
}

impl Drop for Backend {
    fn drop(&mut self) {
        self.shutdown();
    }
}

pub fn url(host: &str, port: u16, path: &str) -> String {
    // DesktopConfig.host is stored without brackets; IPv6 literals need them
    // inside a URL.
    if host.contains(':') {
        format!("http://[{host}]:{port}{path}")
    } else {
        format!("http://{host}:{port}{path}")
    }
}

pub fn health(host: &str, port: u16) -> bool {
    reqwest::blocking::Client::builder()
        .timeout(Duration::from_millis(600))
        .build()
        .and_then(|client| client.get(url(host, port, "/api/system/status")).send())
        .and_then(|response| response.error_for_status())
        .and_then(|response| response.json::<HealthStatus>())
        .map(|status| status.api_version == 2 && status.capabilities.spa)
        .unwrap_or(false)
}

pub fn start_and_wait(config: &DesktopConfig, log: LogSink, output: LogSink) -> Result<Backend> {
    log(format!(
        "Checking for an existing backend at {}",
        url(&config.host, config.port, "/api/system/status")
    ));
    if health(&config.host, config.port) {
        log("Connected to an existing NKAS backend; startup update is skipped.".into());
        return Ok(Backend::external());
    }
    if !config.python.is_file() {
        anyhow::bail!("Python executable not found: {}", config.python.display());
    }
    log("Running project update and dependency checks...".into());
    run_prepare(config, output.clone())?;
    if health(&config.host, config.port) {
        log("A compatible backend became available during preparation.".into());
        return Ok(Backend::external());
    }
    let port = config.port.to_string();
    log(format!(
        "Starting Python backend with {}",
        config.python.display()
    ));
    let mut command = Command::new(&config.python);
    command
        .current_dir(&config.root)
        .args(["gui.py", "--port", port.as_str(), "--electron"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    configure_python_output(&mut command);
    #[cfg(windows)]
    command.creation_flags(0x08000000); // CREATE_NO_WINDOW
    let mut child = command
        .spawn()
        .with_context(|| format!("Unable to start {}", config.python.display()))?;
    let process_id = child.id();
    if let Some(stdout) = child.stdout.take() {
        let _ = spawn_log_reader(stdout, output.clone());
    }
    if let Some(stderr) = child.stderr.take() {
        let _ = spawn_log_reader(stderr, output.clone());
    }
    log(format!(
        "Python backend process started (PID {process_id})."
    ));
    let mut backend = Backend {
        child: Some(child),
        #[cfg(windows)]
        job: None,
    };
    #[cfg(windows)]
    {
        backend.job = Some(assign_kill_job(backend.child.as_ref().unwrap().id())?);
    }

    let started = Instant::now();
    let mut next_notice = Duration::from_secs(2);
    while started.elapsed() < Duration::from_secs(60) {
        if health(&config.host, config.port) {
            log("Backend health check passed.".into());
            confirm_source_update(config);
            return Ok(backend);
        }
        if let Some(status) = backend
            .child
            .as_mut()
            .and_then(|child| child.try_wait().ok())
            .flatten()
        {
            anyhow::bail!("Python backend exited before startup completed ({status})");
        }
        if started.elapsed() >= next_notice {
            log(format!(
                "Waiting for the backend to become ready... {}s",
                started.elapsed().as_secs()
            ));
            next_notice += Duration::from_secs(2);
        }
        thread::sleep(Duration::from_millis(100));
    }
    anyhow::bail!(
        "Timed out waiting 60 seconds for {}",
        url(&config.host, config.port, "/api/system/status")
    )
}

// Older source snapshots may not have the Python-side startup acknowledgement.
// Confirm only a backend started by this shell, never an already-running one.
fn confirm_source_update(config: &DesktopConfig) {
    let journal = config.root.join("tmp/mirror-source/transaction.json");
    let confirmed = (|| -> Result<bool> {
        if !journal.is_file() {
            return Ok(false);
        }
        let record: serde_json::Value = serde_json::from_str(&std::fs::read_to_string(&journal)?)?;
        if record["schema"] != 1 || record["phase"] != "ready" {
            return Ok(false);
        }
        let Some(target) = record["target"].as_str() else { return Ok(false); };
        if !matches!(target.len(), 40 | 64) || !target.bytes().all(|value| value.is_ascii_hexdigit()) {
            return Ok(false);
        }
        let settings: serde_yaml::Value = serde_yaml::from_str(
            &std::fs::read_to_string(config.root.join("config/deploy.yaml"))?,
        )?;
        let git = settings["Deploy"]["Git"]["GitExecutable"].as_str().unwrap_or("toolkit/Git/cmd/git.exe");
        let git = config.root.join(git);
        let mut command = Command::new(git);
        command.current_dir(&config.root).args(["rev-parse", "HEAD"]);
        #[cfg(windows)]
        command.creation_flags(0x08000000);
        let result = command.output()?;
        if result.status.success() && String::from_utf8_lossy(&result.stdout).trim() == target {
            std::fs::remove_file(&journal)?;
            return Ok(true);
        }
        Ok(false)
    })();
    let _ = confirmed;
}

fn run_prepare(config: &DesktopConfig, output: LogSink) -> Result<()> {
    let desktop_pid = std::process::id().to_string();
    let mut command = Command::new(&config.python);
    command
        .current_dir(&config.root)
        .args([
            "-m",
            "deploy.starter",
            "--prepare",
            "--desktop-pid",
            desktop_pid.as_str(),
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    configure_python_output(&mut command);
    #[cfg(windows)]
    command.creation_flags(0x08000000); // CREATE_NO_WINDOW
    let mut child = command.spawn().with_context(|| {
        format!(
            "Unable to run startup update with {}",
            config.python.display()
        )
    })?;
    let stdout_reader = child
        .stdout
        .take()
        .map(|stdout| spawn_log_reader(stdout, output.clone()));
    let stderr_reader = child
        .stderr
        .take()
        .map(|stderr| spawn_log_reader(stderr, output));
    let status = child.wait().context("Unable to wait for startup update")?;
    let stdout = join_log_reader(stdout_reader);
    let stderr = join_log_reader(stderr_reader);
    if status.success() {
        return Ok(());
    }
    let details = if !stderr.trim().is_empty() {
        stderr.trim()
    } else {
        stdout.trim()
    };
    anyhow::bail!(
        "Startup update failed ({}){}{}",
        status,
        if details.is_empty() { "" } else { ": " },
        details
    )
}

fn spawn_log_reader<R>(reader: R, log: LogSink) -> thread::JoinHandle<String>
where
    R: Read + Send + 'static,
{
    thread::spawn(move || {
        let mut captured = String::new();
        let mut reader = BufReader::new(reader);
        let mut buffer = Vec::new();
        loop {
            buffer.clear();
            match reader.read_until(b'\n', &mut buffer) {
                Ok(0) => break,
                Ok(_) => {
                    let line = decode_output_line(&buffer);
                    if !line.trim().is_empty() {
                        log(line.clone());
                        captured.push_str(&line);
                        captured.push('\n');
                    }
                }
                Err(error) => {
                    log(format!("Unable to read process output: {error}"));
                    break;
                }
            }
        }
        captured
    })
}

fn configure_python_output(command: &mut Command) {
    command
        .env("PYTHONUTF8", "1")
        .env("PYTHONIOENCODING", "utf-8:replace")
        .env("PYTHONUNBUFFERED", "1");
}

fn decode_output_line(buffer: &[u8]) -> String {
    let end = buffer
        .iter()
        .rposition(|value| !matches!(value, b'\r' | b'\n'))
        .map_or(0, |index| index + 1);
    let line = &buffer[..end];
    match std::str::from_utf8(line) {
        Ok(line) => line.to_string(),
        Err(_) => {
            let (decoded, _, _) = GBK.decode(line);
            decoded.into_owned()
        }
    }
}

fn join_log_reader(reader: Option<thread::JoinHandle<String>>) -> String {
    reader
        .and_then(|reader| reader.join().ok())
        .unwrap_or_default()
}

#[cfg(windows)]
fn assign_kill_job(process_id: u32) -> Result<HANDLE> {
    unsafe {
        let job = CreateJobObjectW(None, PCWSTR::null())
            .context("Unable to create Windows Job Object")?;
        let mut info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION::default();
        // KILL_ON_JOB_CLOSE: 桌面壳退出时清理后端进程树
        // BREAKAWAY_OK: 允许后端用 CREATE_BREAKAWAY_FROM_JOB 拉起游戏等独立程序，避免被连带终止
        info.BasicLimitInformation.LimitFlags =
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_BREAKAWAY_OK;
        if let Err(error) = SetInformationJobObject(
            job,
            JobObjectExtendedLimitInformation,
            &info as *const _ as *const _,
            std::mem::size_of_val(&info) as u32,
        ) {
            let _ = CloseHandle(job);
            return Err(error).context("Unable to configure Windows Job Object");
        }
        let process = OpenProcess(PROCESS_SET_QUOTA | PROCESS_TERMINATE, false, process_id)
            .context("Unable to open Python process for Job Object assignment")?;
        let assigned = AssignProcessToJobObject(job, process);
        let _ = CloseHandle(process);
        if let Err(error) = assigned {
            let _ = CloseHandle(job);
            return Err(error).context("Unable to assign Python process to Windows Job Object");
        }
        Ok(job)
    }
}
