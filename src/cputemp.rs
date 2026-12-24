//! CPU temperature for the build from the website and GitHub.
//!
//! Most desktops give programs no CPU temperature: reading the sensor takes a
//! kernel driver. This uses PawnIO (https://pawnio.eu), a free, signed driver
//! by another developer, which the user installs. PawnIO only answers
//! administrators, so a small helper (this exe with `--cpu-temp-helper`) runs
//! as a scheduled task from Program Files, where no other program can swap it.
//! It serves the reading to the agent like pulse-agent/sensor_sidecar.py does.
//!
//! None of this exists for Microsoft Store installs, whose rules don't allow
//! sending people to a driver: see `available()` and packaging/README.md.

use std::ffi::c_void;
use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

use windows::core::{w, HSTRING, PCWSTR};
use windows::Win32::Foundation::{CloseHandle, GENERIC_READ, GENERIC_WRITE, HANDLE};
use windows::Win32::Storage::FileSystem::{
    CreateFileW, FILE_FLAGS_AND_ATTRIBUTES, FILE_SHARE_READ, FILE_SHARE_WRITE, OPEN_EXISTING,
};
use windows::Win32::System::Threading::{
    CreateMutexW, GetExitCodeProcess, ReleaseMutex, WaitForSingleObject, INFINITE,
};
use windows::Win32::System::IO::DeviceIoControl;
use windows::Win32::UI::Shell::{ShellExecuteExW, SEE_MASK_NOCLOSEPROCESS, SHELLEXECUTEINFOW};
use winreg::enums::HKEY_LOCAL_MACHINE;
use winreg::RegKey;

/// PawnIO's own download link, the one on its website.
pub const DOWNLOAD_URL: &str =
    "https://github.com/namazso/PawnIO.Setup/releases/latest/download/PawnIO_setup.exe";

/// Where the agent looks for a sensor helper (SIDECAR_SENSORS_URL in agent.py).
const PORT: u16 = 8771;
const TASK: &str = "CoreGauge CPU temperature";
/// This exe under another name, so nothing that closes CoreGauge closes it too.
const HELPER: &str = "CoreGaugeSensor.exe";
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

// ---------- which CPU ----------

#[derive(Clone, Debug, PartialEq)]
enum Maker {
    Amd,
    Intel,
}

#[derive(Clone, Debug, PartialEq)]
struct Cpu {
    maker: Maker,
    name: String,
}

impl Cpu {
    /// None when the sensor modules below don't cover this CPU. `identifier`
    /// is Windows' own: "AMD64 Family 25 Model 33 Stepping 2".
    fn parse(identifier: &str, name: &str) -> Option<Cpu> {
        let mut words = identifier.split_whitespace();
        let arch = words.next()?;
        let family: u32 = words.nth(1)?.parse().ok()?;
        let maker = match (arch, family) {
            ("AMD64", 0x17 | 0x19 | 0x1A) => Maker::Amd, // every Ryzen
            ("Intel64", 6 | 18 | 19) => Maker::Intel,
            _ => return None,
        };
        Some(Cpu { maker, name: name.trim().to_string() })
    }

    fn this_pc() -> Option<Cpu> {
        let key = RegKey::predef(HKEY_LOCAL_MACHINE)
            .open_subkey(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            .ok()?;
        let text = |name: &str| key.get_value::<String, _>(name).unwrap_or_default();
        Cpu::parse(&text("Identifier"), &text("ProcessorNameString"))
    }

    /// The signed PawnIO module that reads this CPU's sensor.
    fn module(&self) -> &'static str {
        match self.maker {
            Maker::Amd => "AMDFamily17.bin",
            Maker::Intel => "IntelMSR.bin",
        }
    }
}

// ---------- what the app shows ----------

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub enum Status {
    /// Nothing to offer: a Store install, a CPU we can't read, or the
    /// temperature already comes from somewhere else.
    #[default]
    Hidden,
    NeedsDriver,
    /// PawnIO is there; the helper isn't.
    ReadyToTurnOn,
    On,
}

/// Can this copy of CoreGauge offer the driver at all?
pub fn available() -> bool {
    !crate::store::is_packaged() && Cpu::this_pc().is_some_and(|cpu| module_source(&cpu).is_file())
}

/// `has_temperature`: the agent on this PC reports one.
pub fn status(has_temperature: bool) -> Status {
    let on = helper_dir().is_some_and(|dir| dir.join(HELPER).is_file());
    decide(has_temperature, on, driver_installed(), other_helper_running)
}

fn decide(has_temperature: bool, on: bool, driver: bool, other_helper: impl Fn() -> bool) -> Status {
    match (on, driver) {
        (true, true) => Status::On,
        _ if has_temperature || other_helper() => Status::Hidden,
        (_, false) => Status::NeedsDriver,
        (false, true) => Status::ReadyToTurnOn,
    }
}

fn driver_installed() -> bool {
    let hklm = RegKey::predef(HKEY_LOCAL_MACHINE);
    [
        r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\PawnIO",
        r"SYSTEM\CurrentControlSet\Services\PawnIO",
    ]
    .iter()
    .any(|key| hklm.open_subkey(key).is_ok())
}

/// The older helper for AMD's Ryzen Master driver may need a moment for its
/// first reading; whoever has it needs nothing from us.
fn other_helper_running() -> bool {
    ask_helper("/health").is_some_and(|body| body.contains("pulse-sensor-sidecar"))
}

/// Why there is no reading, in the helper's words.
pub fn helper_detail() -> Option<String> {
    let body: serde_json::Value = serde_json::from_str(&ask_helper("/sensors")?).ok()?;
    let detail = body["detail"].as_str()?;
    (detail != "ok").then(|| detail.to_string())
}

fn ask_helper(path: &str) -> Option<String> {
    let mut stream =
        TcpStream::connect_timeout(&([127, 0, 0, 1], PORT).into(), Duration::from_millis(500)).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(2))).ok()?;
    write!(stream, "GET {path} HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").ok()?;
    let mut answer = String::new();
    stream.take(8192).read_to_string(&mut answer).ok()?;
    answer.split_once("\r\n\r\n").map(|(_, body)| body.to_string())
}

// ---------- turning it on and off ----------

/// The module as shipped by CoreGauge-Setup.exe, next to the app.
fn module_source(cpu: &Cpu) -> PathBuf {
    let exe = std::env::current_exe().unwrap_or_default();
    exe.with_file_name("pawnio").join(cpu.module())
}

/// A folder only administrators can write to. From the registry, because
/// environment variables of an elevated program can still come from the user.
fn helper_dir() -> Option<PathBuf> {
    let root = machine_value(r"SOFTWARE\Microsoft\Windows\CurrentVersion", "ProgramFilesDir")?;
    Some(Path::new(&root).join("CoreGauge CPU temperature"))
}

fn machine_value(key: &str, name: &str) -> Option<String> {
    RegKey::predef(HKEY_LOCAL_MACHINE).open_subkey(key).ok()?.get_value(name).ok()
}

/// Run `CoreGauge.exe <flag>` as administrator (Windows asks the user) and
/// wait for it. Blocks: not for the UI thread.
pub fn run_as_admin(flag: &str) -> Result<(), String> {
    let exe = HSTRING::from(std::env::current_exe().map_err(|e| e.to_string())?.as_path());
    let flag = HSTRING::from(flag);
    let mut info = SHELLEXECUTEINFOW {
        cbSize: size_of::<SHELLEXECUTEINFOW>() as u32,
        fMask: SEE_MASK_NOCLOSEPROCESS,
        lpVerb: w!("runas"),
        lpFile: PCWSTR(exe.as_ptr()),
        lpParameters: PCWSTR(flag.as_ptr()),
        ..Default::default()
    };
    // SAFETY: the strings outlive the call, and the process handle is ours.
    unsafe {
        ShellExecuteExW(&mut info).map_err(|_| "Windows didn't get permission.".to_string())?;
        WaitForSingleObject(info.hProcess, INFINITE);
        let mut code = 1;
        let _ = GetExitCodeProcess(info.hProcess, &mut code);
        let _ = CloseHandle(info.hProcess);
        if code == 0 { Ok(()) } else { Err("Windows refused the change.".into()) }
    }
}

/// `--install-cpu-temp`, as administrator.
pub fn install() -> Result<(), String> {
    let cpu = Cpu::this_pc().ok_or("this CPU isn't supported")?;
    let dir = helper_dir().ok_or("no Program Files folder")?;
    remove()?;
    let copy = |from: &Path, name: &str| {
        std::fs::copy(from, dir.join(name)).map_err(|e| format!("{}: {e}", from.display()))
    };
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    copy(&module_source(&cpu), cpu.module())?;
    copy(&std::env::current_exe().map_err(|e| e.to_string())?, HELPER)?;
    let xml = dir.join("task.xml");
    let text: Vec<u8> = std::iter::once(0xFEFF)
        .chain(task_xml(&dir).encode_utf16())
        .flat_map(u16::to_le_bytes)
        .collect();
    std::fs::write(&xml, text).map_err(|e| e.to_string())?;
    schtasks(&["/Create", "/F", "/TN", TASK, "/XML", &xml.to_string_lossy()])?;
    schtasks(&["/Run", "/TN", TASK])
}

/// `--remove-cpu-temp`, as administrator. Leaves PawnIO itself alone: other
/// programs may use it, and Windows lists it under installed apps.
pub fn remove() -> Result<(), String> {
    // Both fail when there is no such task, which is fine.
    let _ = schtasks(&["/End", "/TN", TASK]);
    let _ = schtasks(&["/Delete", "/F", "/TN", TASK]);
    let dir = helper_dir().ok_or("no Program Files folder")?;
    let mut last = String::new();
    for _ in 0..20 {
        match std::fs::remove_dir_all(&dir) {
            Err(e) if dir.exists() => last = e.to_string(), // the helper is still closing
            _ => return Ok(()),
        }
        std::thread::sleep(Duration::from_millis(250));
    }
    Err(last)
}

fn schtasks(args: &[&str]) -> Result<(), String> {
    let root = machine_value(r"SOFTWARE\Microsoft\Windows NT\CurrentVersion", "SystemRoot")
        .ok_or("no Windows folder")?;
    let out = Command::new(Path::new(&root).join(r"System32\schtasks.exe"))
        .args(args)
        .creation_flags(CREATE_NO_WINDOW)
        .output()
        .map_err(|e| e.to_string())?;
    if out.status.success() {
        Ok(())
    } else {
        Err(String::from_utf8_lossy(&out.stderr).trim().to_string())
    }
}

/// Start with Windows, as the system account, and start again if it stops.
fn task_xml(dir: &Path) -> String {
    let escape = |p: &Path| p.to_string_lossy().replace('&', "&amp;").replace('<', "&lt;");
    format!(
        r#"<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Reads the CPU temperature for CoreGauge through the PawnIO driver.</Description>
  </RegistrationInfo>
  <Triggers><BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>
  <Principals>
    <Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <RestartOnFailure><Interval>PT1M</Interval><Count>10</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{}</Command>
      <Arguments>--cpu-temp-helper</Arguments>
      <WorkingDirectory>{}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"#,
        escape(&dir.join(HELPER)),
        escape(dir)
    )
}

// ---------- the helper ----------

/// `--cpu-temp-helper`: answer the agent, reading the sensor when asked.
pub fn run_helper() -> Result<(), String> {
    let cpu = Cpu::this_pc().ok_or("this CPU isn't supported")?;
    let module = std::env::current_exe().map_err(|e| e.to_string())?.with_file_name(cpu.module());
    let listener = TcpListener::bind(("127.0.0.1", PORT)).map_err(|e| e.to_string())?;
    let mut driver: Option<PawnIo> = None;
    for stream in listener.incoming().flatten() {
        let _ = answer(stream, || {
            if driver.is_none() {
                let module = std::fs::read(&module).map_err(|e| format!("{}: {e}", cpu.module()))?;
                driver = Some(PawnIo::open(&module)?);
            }
            let reading = read_celsius(&cpu, driver.as_ref().unwrap());
            if reading.is_err() {
                driver = None; // PawnIO was updated or removed: start over next time
            }
            reading
        });
    }
    Ok(())
}

fn answer(mut stream: TcpStream, read: impl FnOnce() -> Result<f64, String>) -> std::io::Result<()> {
    stream.set_read_timeout(Some(Duration::from_millis(500)))?;
    stream.set_write_timeout(Some(Duration::from_millis(500)))?;
    let mut request = Vec::new();
    let mut chunk = [0u8; 1024];
    while !request.windows(4).any(|w| w == b"\r\n\r\n") && request.len() < 8192 {
        match stream.read(&mut chunk)? {
            0 => break,
            n => request.extend_from_slice(&chunk[..n]),
        }
    }
    let (code, body) = if request.starts_with(b"GET /sensors ") {
        let (celsius, detail) = match read() {
            Ok(t) => (Some((t * 10.0).round() / 10.0), "ok".to_string()),
            Err(e) => (None, e),
        };
        let now = std::time::UNIX_EPOCH.elapsed().map(|d| d.as_secs_f64()).unwrap_or(0.0);
        ("200 OK", serde_json::json!({
            "ok": true, "cpuTempC": celsius, "source": "pawnio", "updatedAt": now, "detail": detail,
        }))
    } else if request.starts_with(b"GET /health ") {
        ("200 OK", serde_json::json!({ "ok": true, "role": "coregauge-cpu-temp" }))
    } else {
        ("404 Not Found", serde_json::json!({ "ok": false }))
    };
    let body = body.to_string();
    write!(
        stream,
        "HTTP/1.1 {code}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    )
}

/// An open PawnIO device with one module loaded.
struct PawnIo(HANDLE);

impl PawnIo {
    const LOAD_MODULE: u32 = 41394 << 16 | 0x821 << 2;
    const CALL_FUNCTION: u32 = 41394 << 16 | 0x841 << 2;

    fn open(module: &[u8]) -> Result<PawnIo, String> {
        // SAFETY: plain file open; Drop closes the handle.
        let device = unsafe {
            CreateFileW(
                w!(r"\\?\GLOBALROOT\Device\PawnIO"),
                GENERIC_READ.0 | GENERIC_WRITE.0,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                FILE_FLAGS_AND_ATTRIBUTES(0),
                None,
            )
        }
        .map_err(|e| format!("PawnIO isn't running ({e})"))?;
        let device = PawnIo(device);
        device
            .control(Self::LOAD_MODULE, module, &mut [])
            .map_err(|e| format!("PawnIO refused the sensor module ({e})"))?;
        Ok(device)
    }

    /// Call a function of the module: one number in, one number out.
    fn call(&self, function: &str, argument: u64) -> Result<u64, String> {
        let mut input = [0u8; 40]; // a 32 byte name, then the argument
        input[..function.len()].copy_from_slice(function.as_bytes());
        input[32..].copy_from_slice(&argument.to_le_bytes());
        let mut output = [0u8; 8];
        self.control(Self::CALL_FUNCTION, &input, &mut output)
            .map_err(|e| format!("{function} {argument:#x} failed ({e})"))?;
        Ok(u64::from_le_bytes(output))
    }

    fn control(&self, code: u32, input: &[u8], output: &mut [u8]) -> windows::core::Result<()> {
        let mut returned = 0;
        // SAFETY: both buffers are valid for the lengths passed with them.
        unsafe {
            DeviceIoControl(
                self.0,
                code,
                Some(input.as_ptr() as *const c_void),
                input.len() as u32,
                (!output.is_empty()).then_some(output.as_mut_ptr() as *mut c_void),
                output.len() as u32,
                Some(&mut returned),
                None,
            )
        }
    }
}

impl Drop for PawnIo {
    fn drop(&mut self) {
        // SAFETY: opened in `open`, closed once.
        let _ = unsafe { CloseHandle(self.0) };
    }
}

fn read_celsius(cpu: &Cpu, driver: &PawnIo) -> Result<f64, String> {
    let celsius = match cpu.maker {
        Maker::Amd => {
            let _turn = PciTurn::take()?;
            // THM_TCON_CUR_TMP, the register Linux' k10temp driver reads.
            amd_celsius(driver.call("ioctl_read_smn", 0x0005_9800)? as u32, &cpu.name)
        }
        Maker::Intel => {
            let limit = driver.call("ioctl_read_msr", 0x1A2)?; // IA32_TEMPERATURE_TARGET
            intel_celsius(driver.call("ioctl_read_msr", 0x1B1)?, limit) // IA32_PACKAGE_THERM_STATUS
        }
    };
    if celsius > 0.0 && celsius < 130.0 {
        Ok(celsius)
    } else {
        Err(format!("the sensor gave an impossible {celsius} degrees"))
    }
}

/// Decoding as in Linux' k10temp.
fn amd_celsius(register: u32, cpu_name: &str) -> f64 {
    let mut celsius = (register >> 21) as f64 / 8.0;
    if register & (1 << 19) != 0 || register & (3 << 16) == 3 << 16 {
        celsius -= 49.0; // the sensor's -49 to 206 range
    }
    // The first Ryzens report more than the real temperature, for their fans.
    for (model, extra) in [
        ("AMD Ryzen 5 1600X", 20.0),
        ("AMD Ryzen 7 1700X", 20.0),
        ("AMD Ryzen 7 1800X", 20.0),
        ("AMD Ryzen 7 2700X", 10.0),
        ("AMD Ryzen Threadripper 19", 27.0),
        ("AMD Ryzen Threadripper 29", 27.0),
    ] {
        if cpu_name.starts_with(model) {
            celsius -= extra;
        }
    }
    celsius
}

/// Intel counts down from the temperature at which the CPU slows itself.
fn intel_celsius(package_status: u64, temperature_target: u64) -> f64 {
    let limit = (temperature_target >> 16 & 0xFF) as f64;
    limit - (package_status >> 16 & 0x7F) as f64
}

/// Reading an AMD sensor takes two steps on a shared register. Monitoring
/// tools take turns through this mutex, by common agreement.
struct PciTurn(HANDLE);

impl PciTurn {
    fn take() -> Result<PciTurn, String> {
        // SAFETY: Drop releases and closes the mutex.
        unsafe {
            let mutex = CreateMutexW(None, false, w!(r"Global\Access_PCI")).map_err(|e| e.to_string())?;
            // 0 = ours, 0x80 = ours, its last owner crashed.
            if matches!(WaitForSingleObject(mutex, 200).0, 0 | 0x80) {
                Ok(PciTurn(mutex))
            } else {
                let _ = CloseHandle(mutex);
                Err("another monitoring tool is busy with the sensor".into())
            }
        }
    }
}

impl Drop for PciTurn {
    fn drop(&mut self) {
        // SAFETY: taken in `take`, by this thread.
        unsafe {
            let _ = ReleaseMutex(self.0);
            let _ = CloseHandle(self.0);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn knows_which_cpus_it_can_read() {
        let maker = |id| Cpu::parse(id, " CPU ").map(|c| c.maker);
        assert_eq!(maker("AMD64 Family 25 Model 33 Stepping 2"), Some(Maker::Amd));
        assert_eq!(maker("AMD64 Family 26 Model 68 Stepping 0"), Some(Maker::Amd));
        assert_eq!(maker("Intel64 Family 6 Model 183 Stepping 1"), Some(Maker::Intel));
        assert_eq!(maker("AMD64 Family 21 Model 2 Stepping 0"), None, "older than Ryzen");
        assert_eq!(maker("ARMv8 (64-bit) Family 8 Model 1 Revision 201"), None);
        assert_eq!(maker(""), None);
        assert_eq!(Cpu::parse("Intel64 Family 6 Model 1", " Core i7 ").unwrap().name, "Core i7");
    }

    #[test]
    fn offers_the_driver_only_when_it_would_help() {
        let no = || false;
        assert_eq!(decide(false, false, false, no), Status::NeedsDriver);
        assert_eq!(decide(false, false, true, no), Status::ReadyToTurnOn);
        assert_eq!(decide(false, true, true, no), Status::On);
        assert_eq!(decide(true, true, true, no), Status::On);
        assert_eq!(decide(false, true, false, no), Status::NeedsDriver, "PawnIO was uninstalled");
        assert_eq!(decide(true, false, false, no), Status::Hidden, "already has a temperature");
        assert_eq!(decide(true, false, true, no), Status::Hidden);
        assert_eq!(decide(false, false, false, || true), Status::Hidden, "the Ryzen Master helper is starting");
    }

    #[test]
    fn decodes_amd_temperatures() {
        assert_eq!(amd_celsius(440 << 21, "AMD Ryzen 7 5700X3D"), 55.0);
        assert_eq!(amd_celsius(832 << 21 | 1 << 19, "AMD Ryzen 7 5700X3D"), 55.0);
        assert_eq!(amd_celsius(832 << 21 | 3 << 16, "AMD Ryzen 9 7950X"), 55.0);
        assert_eq!(amd_celsius(832 << 21 | 1 << 16, "AMD Ryzen 9 7950X"), 104.0);
        assert_eq!(amd_celsius(600 << 21, "AMD Ryzen 7 1800X Eight-Core Processor"), 55.0);
    }

    #[test]
    fn decodes_intel_temperatures() {
        assert_eq!(intel_celsius(0x8842_0000, 0x0064_0000), 34.0);
        assert_eq!(intel_celsius(0x8800_0000, 0x1055_0000), 85.0, "bits above the limit are ignored");
    }

    #[test]
    fn answers_like_the_agent_expects() {
        let ask = |path: &str, reading: Result<f64, String>| {
            let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
            let mut client = TcpStream::connect(listener.local_addr().unwrap()).unwrap();
            write!(client, "GET {path} HTTP/1.1\r\nHost: x\r\n\r\n").unwrap();
            answer(listener.accept().unwrap().0, || reading).unwrap();
            let mut text = String::new();
            client.read_to_string(&mut text).unwrap();
            let (head, body) = text.split_once("\r\n\r\n").unwrap();
            (head.to_string(), serde_json::from_str::<serde_json::Value>(body).unwrap())
        };
        let (head, body) = ask("/sensors", Ok(61.249));
        assert!(head.starts_with("HTTP/1.1 200 OK"));
        assert_eq!(body["cpuTempC"], 61.2);
        assert!(body["updatedAt"].as_f64().unwrap() > 1.7e9);
        let (_, body) = ask("/sensors", Err("no driver".into()));
        assert!(body["cpuTempC"].is_null());
        assert_eq!(body["detail"], "no driver");
        assert!(ask("/anything", Ok(1.0)).0.contains("404"));
    }

    #[test]
    fn the_task_survives_odd_folder_names() {
        let xml = task_xml(Path::new(r"C:\Program Files\R&D"));
        assert!(xml.contains(r"<Command>C:\Program Files\R&amp;D\CoreGaugeSensor.exe</Command>"));
    }
}
