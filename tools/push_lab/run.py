import os, subprocess as sp, sys, socket, time, signal, json, urllib.request
from pathlib import Path

root = Path.cwd()
os.chdir(root)
os.umask(0o077)
url = "http://127.0.0.1:5186"
node = "node"
client = urllib.request.build_opener(urllib.request.ProxyHandler({}))
jobs = []


def launch(cmd, log, cwd=root):
    env = dict(
        os.environ,
        PATH=str(root / "node/bin") + ":" + os.environ["PATH"],
        PYTHONPATH=str(root / "back"),
        API_PROXY_TARGET="http://127.0.0.1:8016",
        LAB_PORT="55439",
    )
    with open(log, "w") as out:
        p = sp.Popen(
            cmd, stdout=out, stderr=sp.STDOUT, cwd=cwd, env=env, start_new_session=True
        )
    jobs.append(p)


def wait_for(log, address=None):
    for _ in range(120):
        if jobs[-1].poll() != None:
            break
        if not address:
            if "Ready" in Path(log).read_text():
                return
        else:
            try:
                with client.open(address, timeout=1) as r:
                    if json.load(r)["status"] == "ok":
                        return
            except Exception:
                pass
        time.sleep(0.25)
    raise SystemExit(
        "無法啟動，請查看 " + str(root / log) + "\n" + Path(log).read_text()[-550:]
    )


def stop(*args):
    raise KeyboardInterrupt()


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGHUP, stop)
try:
    for port in [5186, 8016, 55439]:
        with socket.socket() as s:
            if not s.connect_ex(("127.0.0.1", port)):
                sys.exit(f"連接埠 {port} 正在使用，請先結束先前的服務。")
    print("正在啟動本機教室與測試帳號…")
    launch([node, "db.mjs"], "db.log")
    wait_for("db.log")
    launch(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "local_app:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8016",
            "--no-access-log",
        ],
        "api.log",
    )
    wait_for("api.log", "http://127.0.0.1:8016/api/health")
    launch(
        [
            node,
            "node_modules/vite/bin/vite.js",
            "--host",
            "127.0.0.1",
            "--port",
            "5186",
            "--strictPort",
        ],
        "site.log",
        root / "front",
    )
    wait_for("site.log", url + "/api/health")
    print(
        "海大教室借用平台（本機模擬登入）",
        url,
        "\n請保留此視窗，結束時按 Control + C。",
    )
    while all(p.poll() is None for p in jobs):
        time.sleep(1)
    sys.exit("服務意外結束，請查閱 site.log、api.log 和 db.log。")
except KeyboardInterrupt:
    print("正在關閉本機測試站…")
finally:
    for p in reversed(jobs):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=6)
            except sp.TimeoutExpired:
                p.kill()
                p.wait()
