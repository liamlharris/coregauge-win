//! Microsoft Store (MSIX) support.
//!
//! A Store install differs from the portable zip in four ways: its folder is
//! read-only, the HKCU Run key is not honoured, the Store does the updating,
//! and the manifest already carries the firewall rule. Everything here is
//! inert (`is_packaged()` == false) when the exe runs without package identity.

use std::path::PathBuf;
use std::process::Child;
use std::sync::{Mutex, OnceLock};

use windows::core::{w, HSTRING};
use windows::ApplicationModel::Activation::ActivationKind;
use windows::ApplicationModel::{AppInstance, StartupTask, StartupTaskState};
use windows::Win32::Foundation::{CloseHandle, GetLastError, ERROR_ALREADY_EXISTS, ERROR_INSUFFICIENT_BUFFER, HANDLE};
use windows::Win32::Storage::Packaging::Appx::GetCurrentPackageFullName;
use windows::Win32::System::Threading::{CreateEventW, SetEvent, WaitForSingleObject, INFINITE};

/// Must match desktop:StartupTask/@TaskId in packaging/AppxManifest.xml.
const STARTUP_TASK_ID: &str = "CoreGaugeStartup";

/// Agent started by this process, so Quit can stop it again (Store install only).
static AGENT: Mutex<Option<Child>> = Mutex::new(None);

pub fn is_packaged() -> bool {
    static PACKAGED: OnceLock<bool> = OnceLock::new();
    *PACKAGED.get_or_init(|| {
        let mut len = 0;
        // SAFETY: length query only; no buffer is passed.
        unsafe { GetCurrentPackageFullName(&mut len, None) == ERROR_INSUFFICIENT_BUFFER }
    })
}

/// Writable folder shared with the agent, or None when not a Store install.
/// Windows redirects it into the package's own storage, so uninstalling the
/// app removes it. pulse-agent/agent.py resolves the same folder.
pub fn data_dir() -> Option<PathBuf> {
    if !is_packaged() {
        return None;
    }
    let dir = PathBuf::from(std::env::var_os("LOCALAPPDATA")?).join("PulseAgent");
    let _ = std::fs::create_dir_all(&dir);
    Some(dir)
}

/// True when Windows launched us from the startup task (start tray-only).
pub fn launched_at_sign_in() -> bool {
    is_packaged()
        && AppInstance::GetActivatedEventArgs()
            .and_then(|a| a.Kind())
            .is_ok_and(|k| k == ActivationKind::StartupTask)
}

/// Run a WinRT call that blocks on an async operation off the UI thread (STA).
fn off_ui_thread<T: Send + 'static>(
    f: impl FnOnce() -> windows::core::Result<T> + Send + 'static,
) -> Result<T, String> {
    std::thread::spawn(f)
        .join()
        .map_err(|_| "startup task call failed".to_string())?
        .map_err(|e| e.message())
}

fn is_on(state: StartupTaskState) -> bool {
    state == StartupTaskState::Enabled || state == StartupTaskState::EnabledByPolicy
}

pub fn startup_enabled() -> bool {
    off_ui_thread(|| StartupTask::GetAsync(&HSTRING::from(STARTUP_TASK_ID))?.join()?.State())
        .is_ok_and(is_on)
}

pub fn set_startup(on: bool) -> Result<(), String> {
    let state = off_ui_thread(move || {
        let task = StartupTask::GetAsync(&HSTRING::from(STARTUP_TASK_ID))?.join()?;
        if on {
            task.RequestEnableAsync()?.join()
        } else {
            task.Disable()?;
            task.State()
        }
    })?;
    if on && !is_on(state) {
        // Windows never lets an app undo the user's own choice.
        return Err("turned off in Windows \u{2014} enable it in Settings > Apps > Startup".into());
    }
    Ok(())
}

/// Installed copies are launched from Start, where a second click means "show me
/// the window" (closing only hides to the tray). Returns false when another
/// instance is already running; that instance has then been asked to show.
/// `show` runs on a background thread each time a later launch asks for it.
pub fn claim_single_instance(show: impl Fn() + Send + 'static) -> bool {
    if !is_packaged() && !crate::update::is_installed() {
        return true;
    }
    // SAFETY: plain Win32 calls on a handle this function owns.
    unsafe {
        let Ok(event) = CreateEventW(None, false, false, w!("Local\\CoreGaugeShowWindow")) else {
            return true;
        };
        if GetLastError() == ERROR_ALREADY_EXISTS {
            let _ = SetEvent(event);
            let _ = CloseHandle(event);
            return false;
        }
        let raw = event.0 as usize; // HANDLE is not Send
        std::thread::spawn(move || {
            while WaitForSingleObject(HANDLE(raw as *mut _), INFINITE).0 == 0 {
                show();
            }
        });
    }
    true
}

pub fn remember_agent(child: Child) {
    if is_packaged() {
        *AGENT.lock().unwrap() = Some(child);
    }
}

/// Quit means quit for a Store install: nothing keeps serving afterwards.
pub fn stop_agent() {
    if let Some(mut child) = AGENT.lock().unwrap().take() {
        let _ = child.kill();
        let _ = child.wait();
    }
}
