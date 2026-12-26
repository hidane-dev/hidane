//! `hidane exec -- <command>`: hidane standing in for the official emulator under firebase-tools
//! (ADR 0006). The command sees a `java` that is hidane and a placeholder jar, as firebase-tools
//! would run them: `java -version`, then `java <-D…> -jar <jar> <flags>`.
#![cfg(unix)]

use std::{
    io::{Read, Write},
    net::{TcpListener, TcpStream},
    process::{Command, Stdio},
    time::{Duration, Instant},
};

const BIN: &str = env!("CARGO_BIN_EXE_hidane");

/// A directory for `PATH`, empty or holding a stand-in `java` that prints `java_says` and its
/// arguments, like a real Java would print its version on stderr.
fn path_dir(name: &str, java_says: Option<&str>) -> std::path::PathBuf {
    let dir = std::env::temp_dir().join(format!("hidane-launch-{}-{name}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    if let Some(says) = java_says {
        use std::os::unix::fs::PermissionsExt as _;
        let java = dir.join("java");
        std::fs::write(&java, format!("#!/bin/sh\necho '{says}' \"$@\" >&2\n")).unwrap();
        std::fs::set_permissions(&java, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    dir
}

/// `hidane exec -- /bin/sh -c <script>` with `PATH` set to `dir`; its exit code and output.
fn exec(dir: &std::path::Path, script: &str) -> (i32, String) {
    let output = Command::new(BIN)
        .args(["exec", "--", "/bin/sh", "-c", script])
        .env("PATH", dir)
        .output()
        .unwrap();
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    (output.status.code().unwrap_or(-1), text)
}

#[test]
fn java_is_hidane_and_the_jar_is_a_placeholder() {
    let (code, out) = exec(
        &path_dir("layout", None),
        r#"command -v java; echo "${FIRESTORE_EMULATOR_BINARY_PATH##*/}"; test -f "$FIRESTORE_EMULATOR_BINARY_PATH" && echo exists"#,
    );
    assert_eq!(code, 0, "{out}");
    let lines: Vec<&str> = out.lines().collect();
    assert!(lines[0].ends_with("/java"), "{out}");
    assert_eq!(lines[1..], ["hidane-firestore.jar", "exists"]);
}

/// The probe firebase-tools runs before starting a JVM emulator.
const PROBE: &str = "java -Duser.language=en -Dfile.encoding=UTF-8 -version";

#[test]
fn the_version_probe_passes_without_a_jdk() {
    let (code, out) = exec(&path_dir("no-java", None), PROBE);
    assert_eq!(code, 0, "{out}");
    // firebase-tools 16 refuses to start the Firestore emulator on a Java older than 25.
    assert!(out.contains(r#"version "25"#), "{out}");
}

#[test]
fn a_recent_java_answers_the_probe_itself_and_an_old_one_does_not() {
    let (code, out) = exec(
        &path_dir("java25", Some(r#"openjdk version "25.0.1""#)),
        PROBE,
    );
    assert_eq!(
        (code, out.trim()),
        (
            0,
            r#"openjdk version "25.0.1" -Duser.language=en -Dfile.encoding=UTF-8 -version"#
        )
    );
    // Older than firebase-tools 16 accepts: hidane answers for it, as it does without a Java.
    for (name, version) in [("java17", "17.0.9"), ("java21", "21.0.9")] {
        let line = format!(r#"openjdk version "{version}""#);
        let (code, out) = exec(&path_dir(name, Some(line.as_str())), PROBE);
        assert_eq!(code, 0, "{out}");
        assert!(
            out.contains(r#"version "25""#) && !out.contains(version),
            "{out}"
        );
    }
}

/// Like a version manager's shim (mise, asdf) with no Java behind it: it runs the first `java`
/// on `PATH`, which is hidane's again. It gives up after a few rounds, so a regression fails
/// instead of spawning processes forever.
fn version_manager_dir(name: &str) -> std::path::PathBuf {
    use std::os::unix::fs::PermissionsExt as _;
    let dir = path_dir(name, None);
    let java = dir.join("java");
    std::fs::write(
        &java,
        "#!/bin/sh\nROUNDS=$((${ROUNDS:-0} + 1)); export ROUNDS\n[ \"$ROUNDS\" -gt 5 ] && { echo looped >&2; exit 9; }\nexec java \"$@\"\n",
    )
    .unwrap();
    std::fs::set_permissions(&java, std::fs::Permissions::from_mode(0o755)).unwrap();
    dir
}

#[test]
fn a_version_manager_shim_does_not_send_the_probe_round_in_circles() {
    let (code, out) = exec(&version_manager_dir("manager-probe"), PROBE);
    assert_eq!(code, 0, "{out}");
    assert!(
        out.contains(r#"version "25""#) && !out.contains("looped"),
        "{out}"
    );
    let (code, out) = exec(
        &version_manager_dir("manager-jar"),
        "java -jar /x/firebase-database-emulator.jar",
    );
    assert_eq!(code, 127, "{out}");
    assert!(out.contains("leads back to hidane"), "{out}");
}

#[test]
fn other_jars_go_to_the_real_java() {
    let (code, out) = exec(
        &path_dir("forward", Some("real java")),
        "java -Duser.language=en -jar /x/firebase-database-emulator.jar --port 9000",
    );
    assert_eq!(code, 0, "{out}");
    assert_eq!(
        out.trim(),
        "real java -Duser.language=en -jar /x/firebase-database-emulator.jar --port 9000"
    );
}

#[test]
fn other_jars_need_a_real_java() {
    let (code, out) = exec(
        &path_dir("missing", None),
        "java -jar /x/firebase-database-emulator.jar",
    );
    assert_eq!(code, 127, "{out}");
    assert!(out.contains("no java other than hidane's"), "{out}");
}

#[test]
fn without_a_command_exec_explains_itself() {
    let output = Command::new(BIN).arg("exec").output().unwrap();
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("hidane exec"));
}

#[test]
fn the_jar_runs_the_emulator_and_exec_ends_with_it() {
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    // What firebase-tools 15.33.0 runs for the Firestore emulator.
    let script = format!(
        r#"exec java -Dgoogle.cloud_firestore.debug_log_level=FINE -Duser.language=en -jar "$FIRESTORE_EMULATOR_BINARY_PATH" --host 127.0.0.1 --port {port} --websocket_port 0 --project_id demo-hidane --single_project_mode true"#
    );
    let mut child = Command::new(BIN)
        .args(["exec", "--", "/bin/sh", "-c", &script])
        .env("PATH", path_dir("serve", None))
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .unwrap();
    let start = Instant::now();
    let mut stream = loop {
        match TcpStream::connect(("127.0.0.1", port)) {
            Ok(stream) => break stream,
            Err(_) if start.elapsed() < Duration::from_secs(10) => {
                std::thread::sleep(Duration::from_millis(20));
            }
            Err(err) => panic!("the emulator did not start: {err}"),
        }
    };
    stream
        .write_all(b"POST /shutdown HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        .unwrap();
    let mut answer = String::new();
    stream.read_to_string(&mut answer).unwrap();
    assert!(answer.ends_with("Shutting down...\n"), "{answer}");
    let status = child.wait().unwrap();
    assert_eq!(status.code(), Some(0), "exec ends with the command's code");
}

/// What Testcontainers' gcloud modules start hidane's container image with, after its
/// entrypoint: `/bin/sh -c "gcloud beta emulators firestore start --host-port …"`
/// (docs/testcontainers.md). hidane reads the gcloud command line itself.
#[test]
fn a_gcloud_command_line_after_sh_c_runs_the_emulator() {
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let script = format!(
        "gcloud beta emulators firestore start --host-port 127.0.0.1:{port} --project=demo-hidane"
    );
    let mut child = Command::new(BIN)
        .args(["/bin/sh", "-c", &script])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    // The line the modules wait for, from the banner.
    let mut stdout = child.stdout.take().unwrap();
    let mut seen = String::new();
    let mut buf = [0; 256];
    while !seen.contains("Dev App Server is now running.") {
        let n = stdout.read(&mut buf).unwrap();
        assert!(n > 0, "no banner: {seen}");
        seen.push_str(&String::from_utf8_lossy(&buf[..n]));
    }
    assert!(
        seen.contains(&format!("API endpoint: http://127.0.0.1:{port}")),
        "{seen}"
    );
    let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
    stream
        .write_all(b"POST /shutdown HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        .unwrap();
    let mut answer = String::new();
    stream.read_to_string(&mut answer).unwrap();
    let status = child.wait().unwrap();
    assert_eq!(status.code(), Some(0));
    let mut stderr = String::new();
    child
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut stderr)
        .unwrap();
    assert!(
        stderr.contains(&format!(
            "in place of `gcloud emulators firestore start`, with: hidane --host 127.0.0.1 --port {port}"
        )),
        "{stderr}"
    );
}

/// `gcloud emulators firestore start --database-mode=datastore-mode`, as Testcontainers' Go module
/// passes it with `WithDatastoreMode()` (#81): the banner names the mode, the Datastore API is
/// served and the Firestore API refused.
#[test]
fn a_gcloud_command_line_in_datastore_mode_serves_datastore() {
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let script = format!(
        "gcloud beta emulators firestore start --host-port 127.0.0.1:{port} --database-mode=datastore-mode --project=demo-hidane"
    );
    let mut child = Command::new(BIN)
        .args(["/bin/sh", "-c", &script])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdout = child.stdout.take().unwrap();
    let mut seen = String::new();
    let mut buf = [0; 256];
    while !seen.contains("Dev App Server is now running.") {
        let n = stdout.read(&mut buf).unwrap();
        assert!(n > 0, "no banner: {seen}");
        seen.push_str(&String::from_utf8_lossy(&buf[..n]));
    }
    assert!(
        seen.contains("Database Mode: CLOUD_FIRESTORE_IN_DATASTORE_MODE"),
        "{seen}"
    );
    let request = |head: &str, body: &str| {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        stream
            .write_all(
                format!(
                    "{head} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                    body.len()
                )
                .as_bytes(),
            )
            .unwrap();
        let mut answer = String::new();
        stream.read_to_string(&mut answer).unwrap();
        answer
    };
    let lookup = request(
        "POST /v1/projects/demo-hidane:lookup",
        r#"{"keys":[{"path":[{"kind":"Task","name":"t1"}]}]}"#,
    );
    assert!(lookup.starts_with("HTTP/1.1 200"), "{lookup}");
    assert!(lookup.contains("\"missing\""), "{lookup}");
    let firestore = request(
        "GET /v1/projects/demo-hidane/databases/(default)/documents/c/d",
        "",
    );
    assert!(
        firestore.contains("Database mode not set to Firestore Mode"),
        "{firestore}"
    );
    request("POST /shutdown", "");
    assert_eq!(child.wait().unwrap().code(), Some(0));
}

/// `--import-data` in Datastore mode reads the export as that mode writes it, the official
/// emulator's export of `fixtures/datastore_export.json` (#81).
#[test]
fn datastore_mode_imports_its_own_exports_at_startup() {
    use base64::Engine;
    let fixture: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/datastore_export.json")).unwrap();
    let dir = std::env::temp_dir().join(format!("hidane-launch-import-{}", std::process::id()));
    for (relative, data) in fixture["files"].as_object().unwrap() {
        let path = dir.join(relative);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(data.as_str().unwrap())
            .unwrap();
        std::fs::write(&path, bytes).unwrap();
    }
    let port = TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port();
    let metadata = dir.join("named/named.overall_export_metadata");
    let mut child = Command::new(BIN)
        .args([
            "--database-mode",
            "datastore-mode",
            "--port",
            &port.to_string(),
        ])
        .arg("--import-data")
        .arg(&metadata)
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let mut stdout = child.stdout.take().unwrap();
    let mut seen = String::new();
    let mut buf = [0; 256];
    while !seen.contains("Dev App Server is now running.") {
        let n = stdout.read(&mut buf).unwrap();
        assert!(n > 0, "no banner: {seen}");
        seen.push_str(&String::from_utf8_lossy(&buf[..n]));
    }
    let request = |head: &str, body: &str| {
        let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
        stream
            .write_all(
                format!(
                    "{head} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                    body.len()
                )
                .as_bytes(),
            )
            .unwrap();
        let mut answer = String::new();
        stream.read_to_string(&mut answer).unwrap();
        answer
    };
    let lookup = request(
        "POST /v1/projects/demo-export:lookup",
        r#"{"keys":[{"path":[{"kind":"U","name":"u"}]}]}"#,
    );
    assert!(lookup.contains("\"found\""), "{lookup}");
    assert!(lookup.contains("\"stringValue\": \"u\""), "{lookup}");
    request("POST /shutdown", "");
    assert_eq!(child.wait().unwrap().code(), Some(0));
    std::fs::remove_dir_all(&dir).unwrap();
}

/// hidane's image has no shell: a script that is not a gcloud command line it serves stops
/// with the reason, and a flag hidane rejects stops it as it would stop hidane.
#[test]
fn other_scripts_and_unserved_flags_are_refused() {
    for (script, code, says) in [
        ("echo hello", 127, "hidane's image has no shell"),
        (
            "gcloud beta emulators firestore start | tee log",
            127,
            "`|` would need a shell",
        ),
        (
            "gcloud beta emulators firestore start --store-on-disk",
            2,
            "`--store-on-disk` is not a flag",
        ),
        (
            "gcloud beta emulators firestore start --database-mode=bogus",
            1,
            "Unsupported database mode: bogus",
        ),
    ] {
        let output = Command::new(BIN)
            .args(["/bin/sh", "-c", script])
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.code(), Some(code), "{script}: {stderr}");
        assert!(stderr.contains(says), "{script}: {stderr}");
        assert!(!stderr.contains("running"), "{script}: {stderr}");
    }
}

/// A free port on 127.0.0.1.
fn free_port() -> u16 {
    TcpListener::bind("127.0.0.1:0")
        .unwrap()
        .local_addr()
        .unwrap()
        .port()
}

/// Reads stdout until the banner's last line; the banner's lines.
fn banner(stdout: &mut impl Read) -> String {
    let mut seen = String::new();
    let mut buf = [0; 256];
    while !seen.contains("Dev App Server is now running.") {
        let n = stdout.read(&mut buf).unwrap();
        assert!(n > 0, "no banner: {seen}");
        seen.push_str(&String::from_utf8_lossy(&buf[..n]));
    }
    seen
}

/// One HTTP/1.1 request; the status and the body.
fn http(port: u16, method: &str, path: &str, body: Option<&str>) -> (u16, String) {
    let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
    let body = body.unwrap_or_default();
    stream
        .write_all(
            format!(
                "{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nAuthorization: Bearer owner\r\nContent-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",
                body.len()
            )
            .as_bytes(),
        )
        .unwrap();
    let mut answer = String::new();
    stream.read_to_string(&mut answer).unwrap();
    let status = answer[9..12].parse().unwrap();
    let body = answer
        .split_once("\r\n\r\n")
        .map(|(_, b)| b.to_owned())
        .unwrap_or_default();
    (status, body)
}

/// How the official emulator starts with each flag (`fixtures/startup_flags.json`, from
/// `tools/oracle/startup_flags.py`): the banner's edition and mode, or the exit code and the
/// message it stops with.
#[test]
fn starts_and_refusals_like_the_official_emulator() {
    let fixture: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/startup_flags.json")).unwrap();
    let mut differences = Vec::new();
    for start in fixture["starts"].as_array().unwrap() {
        let flags: Vec<&str> = start["flags"]
            .as_array()
            .unwrap()
            .iter()
            .map(|f| f.as_str().unwrap())
            .collect();
        let port = free_port().to_string();
        let mut child = Command::new(BIN)
            .args(["--host", "127.0.0.1", "--port", &port])
            .args(&flags)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        if let Some(code) = start["exit"].as_i64() {
            let output = child.wait_with_output().unwrap();
            let stderr = String::from_utf8_lossy(&output.stderr);
            let message = start["message"].as_str().unwrap();
            if i64::from(output.status.code().unwrap_or(-1)) != code || !stderr.contains(message) {
                differences.push(format!(
                    "{flags:?}: official exit {code}, {message:?}; hidane {:?}, {stderr:?}",
                    output.status.code()
                ));
            }
            continue;
        }
        let printed = banner(child.stdout.as_mut().unwrap());
        let lines: Vec<&str> = printed
            .lines()
            .filter(|l| l.starts_with("Database Edition: ") || l.starts_with("Database Mode: "))
            .collect();
        let expected: Vec<&str> = start["started"]
            .as_array()
            .unwrap()
            .iter()
            .map(|l| l.as_str().unwrap())
            .collect();
        if lines != expected {
            differences.push(format!(
                "{flags:?}: official {expected:?}, hidane {lines:?}"
            ));
        }
        http(port.parse().unwrap(), "POST", "/shutdown", None);
        child.wait().unwrap();
    }
    assert!(differences.is_empty(), "{}", differences.join("\n"));
}

/// `--require_indexes` in Firestore Native mode (`fixtures/startup_flags.json`): the emulator
/// starts, every query is refused before it is read, and other requests are served.
#[test]
fn queries_are_refused_with_require_indexes_in_firestore_mode() {
    let fixture: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/startup_flags.json")).unwrap();
    let run = &fixture["index_enforcement_in_firestore_mode"];
    let port = free_port();
    let mut child = Command::new(BIN)
        .args(["--host", "127.0.0.1", "--port", &port.to_string()])
        .args(["--require_indexes"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    banner(child.stdout.as_mut().unwrap());
    let mut differences = Vec::new();
    for request in run["requests"].as_array().unwrap() {
        let body = (!request["body"].is_null()).then(|| request["body"].to_string());
        let (status, answer) = http(
            port,
            request["method"].as_str().unwrap(),
            request["path"].as_str().unwrap(),
            body.as_deref(),
        );
        let message = serde_json::from_str::<serde_json::Value>(&answer)
            .ok()
            .and_then(|j| j["error"]["message"].as_str().map(str::to_owned));
        let expected = request["message"].as_str().map(str::to_owned);
        if i64::from(status) != request["status"].as_i64().unwrap()
            || (status >= 400 && message != expected)
        {
            differences.push(format!(
                "{}: official {} {expected:?}, hidane {status} {message:?}",
                request["name"], request["status"]
            ));
        }
    }
    http(port, "POST", "/shutdown", None);
    child.wait().unwrap();
    assert!(differences.is_empty(), "{}", differences.join("\n"));
}
