use std::path::PathBuf;
use std::process::Command;

fn main() {
    slint_build::compile("ui/app.slint").expect("failed to compile ui/app.slint");

    println!("cargo:rerun-if-changed=ui/app.rc");
    println!("cargo:rerun-if-changed=ui/app-icon.ico");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows") {
        let out_dir = PathBuf::from(std::env::var("OUT_DIR").unwrap());
        let obj = out_dir.join("app_res.o");
        let status = Command::new("windres")
            .args(["ui/app.rc", "-O", "coff", "-o"])
            .arg(&obj)
            .status();
        if let Ok(s) = status {
            if s.success() {
                println!("cargo:rustc-link-arg={}", obj.display());
            }
        }
    }
}
