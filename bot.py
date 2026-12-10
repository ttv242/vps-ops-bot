import pathlib
from datetime import datetime
import os, logging, re, time, json, html, random, threading, subprocess, http.client, socket, urllib.request, urllib.parse, urllib.error

TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ALLOWED_CHAT_ID = str(os.environ["TELEGRAM_CHAT_ID"])
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

AUTO_REPORT_EVERY_MIN = os.environ.get("AUTO_REPORT_EVERY_MINUTE", "0").strip() == "1"
AUTO_RANDOM_TASK = os.environ.get("AUTO_RANDOM_TASK", "1").strip() == "1"
AUTO_MAINTENANCE = os.environ.get("AUTO_MAINTENANCE", "1").strip() == "1"
RANDOM_TASK_INTERVAL_SEC = int(os.environ.get("RANDOM_TASK_INTERVAL_SEC", "240"))
RANDOM_TASK_USE_GEMINI = os.environ.get("RANDOM_TASK_USE_GEMINI", "1").strip() == "1"
LOW_MEM_MB = int(os.environ.get("LOW_MEM_MB", "350"))
DISK_WARN_PCT = int(os.environ.get("DISK_WARN_PCT", "80"))
ALERT_COOLDOWN_SEC = int(os.environ.get("ALERT_COOLDOWN_SEC", "240"))
AUTO_MAX_STEPS = int(os.environ.get("AUTO_MAX_STEPS", "3"))
MEMORY_FILE = os.environ.get("BOT_MEMORY_FILE", "/app/ops_host/data/memory_log.json")
TARGET_BOT_FILE = os.environ.get("TARGET_BOT_FILE", "/app/bot.py")

TG_API = f"https://api.telegram.org/bot{TOKEN}"
GEMINI_MODELS = ["gemini-3.5-flash-lite", "gemini-flash-latest"]

ENV_CONTEXT = (
    "Môi trường thực thi: container python:3.12-slim (working_dir=/app). "
    "KHÔNG có sẵn lệnh `curl` và `docker` CLI; có sẵn `python3` (urllib.request, http.client, socket) "
    "và `/var/run/docker.sock` để gọi Docker Engine API qua Unix socket.\n"
    "Mẫu gọi Docker socket chuẩn: s=socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.connect('/var/run/docker.sock'); "
    "conn=http.client.HTTPConnection('localhost', timeout=10); conn.sock=s; conn.request('GET', '/containers/json?all=1')"
)

state_lock = threading.RLock()
last_alert_ts = 0.0
last_alert_sig = ""
pending_cmds = {}
memory_log = []
last_failure_ctx = ""


def esc(s):
    return html.escape(str(s or ""), quote=True)


def strip_tags(s):
    return re.sub(r"<[^>]+>", "", str(s or ""))


def redact_secrets(text):
    s = str(text or "")
    if TOKEN:
        s = s.replace(TOKEN, "***TG_TOKEN***")
    if GEMINI_KEY:
        s = s.replace(GEMINI_KEY, "***GEMINI_KEY***")
    s = re.sub(r"(TELEGRAM_BOT_TOKEN|GEMINI_API_KEY)=\S+", r"\1=***REDACTED***", s)
    return s


OFFSET_FILE = os.environ.get("BOT_OFFSET_FILE", "/app/ops_host/data/last_update_id.txt")


def load_saved_offset():
    try:
        q = pathlib.Path(OFFSET_FILE)
        t = q.read_text(encoding="utf-8").strip()
        return int(t) if q.exists() and t.isdigit() else None
    except Exception:
        return None


def save_offset(v):
    try:
        q = pathlib.Path(OFFSET_FILE)
        q.parent.mkdir(parents=True, exist_ok=True)
        q.write_text(str(v), encoding="utf-8")
    except Exception as e:
        try:
            err_p = pathlib.Path("data/poll_err.log")
            err_p.parent.mkdir(parents=True, exist_ok=True)
            err_p.open("a", encoding="utf-8").write("save_offset_err: " + type(e).__name__ + ": " + str(e) + "\n")
        except Exception:
            pass
    with state_lock:
        memory_log.append(redact_secrets(f"offset={v}")[:600])
        if len(memory_log) > 20:
            del memory_log[:-20]
        save_memory()


def save_memory():
    try:
        mp = pathlib.Path(MEMORY_FILE)
        mp.parent.mkdir(parents=True, exist_ok=True)
        with state_lock:
            snap = list(memory_log[-20:])
        mp.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def load_memory():
    try:
        mp = pathlib.Path(MEMORY_FILE)
        if not mp.exists():
            return
        data = json.loads(mp.read_text(encoding="utf-8"))
        if isinstance(data, list):
            with state_lock:
                memory_log.clear()
                memory_log.extend(str(x)[:600] for x in data[-20:])
    except Exception:
        pass

def get_memory_text():
    with state_lock:
        return "\n".join(f"- {x}" for x in memory_log[-10:]) or "(chưa có lịch sử)"


def tg_post(method, payload):
    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(f"{TG_API}/{method}", data=data)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def send_tg_html(chat_id, text, buttons=None):
    safe = redact_secrets((text or "(no output)").strip())
    chunks = [safe[i:i + 3600] for i in range(0, len(safe), 3600)] or ["(no output)"]
    for idx, chunk in enumerate(chunks):
        payload = {
            "chat_id": chat_id,
            "text": chunk,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if buttons and idx == len(chunks) - 1:
            payload["reply_markup"] = json.dumps({"inline_keyboard": buttons}, ensure_ascii=False)
        try:
            tg_post("sendMessage", payload)
        except Exception:
            plain_payload = {"chat_id": chat_id, "text": html.unescape(strip_tags(chunk))}
            if buttons and idx == len(chunks) - 1:
                plain_payload["reply_markup"] = json.dumps({"inline_keyboard": buttons}, ensure_ascii=False)
            tg_post("sendMessage", plain_payload)


def run_shell_cmd(cmd, timeout=30):
    global last_failure_ctx
    c = (cmd or "").strip()
    if not c:
        return "(lệnh trống)", False
    try:
        p = subprocess.run(["/bin/sh", "-c", c], capture_output=True, text=True, timeout=timeout)
        has_err = (p.returncode != 0) or bool((p.stderr or "").strip())
        out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr else "")
        out = redact_secrets(out.strip() or f"(hoàn tất, exit code {p.returncode})")
        trimmed = out[:3400]
        push_memory(f"CMD: {c} -> rc={p.returncode} | {trimmed[:220]}")
        if has_err:
            with state_lock:
                last_failure_ctx = f"Lệnh: {c}\nExit code: {p.returncode}\nOutput:\n{trimmed[:1500]}"
        return trimmed, has_err
    except subprocess.TimeoutExpired:
        msg = f"⏱️ Lệnh vượt quá {timeout}s."
        with state_lock:
            last_failure_ctx = f"Lệnh: {c}\nLỗi: {msg}"
        push_memory(f"CMD: {c} -> TIMEOUT")
        return msg, True
    except Exception as e:
        msg = f"❌ Lỗi thực thi: {redact_secrets(e)}"
        with state_lock:
            last_failure_ctx = f"Lệnh: {c}\nLỗi: {msg}"
        push_memory(f"CMD: {c} -> ERR {e}")
        return msg, True


def get_uptime_str():
    with open("/proc/uptime", "r") as f:
        secs = int(float(f.read().split()[0]))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    return f"{days}d {hours}h {mins}m"


def get_cpu_str():
    cores = 0
    try:
        with open("/proc/cpuinfo", "r") as f:
            cores = sum(1 for line in f if line.startswith("processor"))
    except Exception:
        cores = 0
    load1 = load5 = load15 = "0.00"
    try:
        with open("/proc/loadavg", "r") as f:
            parts = f.read().split()
            if len(parts) >= 3:
                load1, load5, load15 = parts[0], parts[1], parts[2]
    except Exception:
        pass
    core_txt = f"{cores} vCPU" if cores else "CPU"
    return f"{core_txt} | Load {load1}/{load5}/{load15}"


def read_mem_stats():
    info = {}
    with open("/proc/meminfo", "r") as f:
        for line in f:
            parts = line.split(":", 1)
            if len(parts) == 2:
                val = parts[1].strip().split()[0]
                if val.isdigit():
                    info[parts[0].strip()] = int(val) / 1024.0
    ram_total = info.get("MemTotal", 0.0)
    ram_avail = info.get("MemAvailable", 0.0)
    ram_used = max(0.0, ram_total - ram_avail)
    swap_total = info.get("SwapTotal", 0.0)
    swap_free = info.get("SwapFree", 0.0)
    swap_used = max(0.0, swap_total - swap_free)
    return {
        "ram_total": ram_total,
        "ram_avail": ram_avail,
        "ram_used": ram_used,
        "swap_total": swap_total,
        "swap_used": swap_used,
    }


def get_disk_root():
    p = subprocess.run(["df", "-h", "/"], capture_output=True, text=True, timeout=10)
    lines = (p.stdout or "").strip().splitlines()
    last = lines[-1] if lines else ""
    parts = last.split()
    pct = 0
    summary = last
    if len(parts) >= 5:
        summary = f"{parts[2]}/{parts[1]} ({parts[4]}, trống {parts[3]})"
        pct_str = parts[4].rstrip("%")
        if pct_str.isdigit():
            pct = int(pct_str)
    return pct, summary


def docker_api_req(method, path):
    sock_path = "/var/run/docker.sock"
    if not os.path.exists(sock_path):
        return None, "Không thấy /var/run/docker.sock"
    conn = http.client.HTTPConnection("localhost")
    conn.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    conn.sock.settimeout(15)
    conn.sock.connect(sock_path)
    conn.request(method, path)
    resp = conn.getresponse()
    body = resp.read().decode(errors="replace")
    conn.close()
    if resp.status not in (200, 201, 204):
        return None, f"Docker API {resp.status}: {body[:250]}"
    return (json.loads(body) if body.strip() else {}), None


def get_docker_details():
    containers, err = docker_api_req("GET", "/containers/json?all=1")
    if err:
        return [], err, err
    if not containers:
        return [], [], "Không có container nào."
    lines = []
    issues = []
    running_cnt = 0
    for c in containers:
        cid = c.get("Id", "")[:12]
        names = ",".join(n.lstrip("/") for n in c.get("Names", []))
        state = c.get("State", "")
        status = c.get("Status", "")
        if state == "running":
            running_cnt += 1
        restart_cnt = 0
        oom_killed = False
        if cid:
            insp, _ = docker_api_req("GET", f"/containers/{cid}/json")
            if isinstance(insp, dict):
                restart_cnt = int(insp.get("RestartCount", 0) or 0)
                st = insp.get("State") or {}
                oom_killed = bool(st.get("OOMKilled", False))
        badge = ""
        if oom_killed:
            badge = " [OOMKilled]"
        elif state != "running" or "restarting" in status.lower():
            badge = f" [{state.upper()}]"
        elif restart_cnt > 0:
            badge = f" [↻{restart_cnt}]"
        lines.append(f"• <code>{esc(names)}</code>: {esc(status)}{esc(badge)}")
        if oom_killed or state != "running" or "restarting" in status.lower():
            issues.append(f"Container {names}: state={state}, status={status}, oom={oom_killed}, restarts={restart_cnt}")
    header = f"<b>Docker ({running_cnt}/{len(containers)} running):</b>"
    return containers, issues, header + "\n" + "\n".join(lines)


def prune_dangling_images():
    res, err = docker_api_req("POST", '/images/prune?filters=%7B%22dangling%22%3A%7B%22true%22%3Atrue%7D%7D')
    if err:
        return f"Dọn image lỗi: {err}"
    reclaimed = int(res.get("SpaceReclaimed", 0) or 0)
    mb = reclaimed / (1024 * 1024)
    deleted = len(res.get("ImagesDeleted") or [])
    return f"Đã dọn {deleted} dangling image, giải phóng ~{mb:.1f} MB."


def get_oom_tail():
    p = subprocess.run(["dmesg", "-T"], capture_output=True, text=True, timeout=10)
    lines = [ln for ln in (p.stdout or "").splitlines() if re.search(r"oom|killed process|out of memory", ln, re.IGNORECASE)]
    return ("\n".join(lines[-5:]) or "(no output)")[:2500]


def call_gemini_model(model, prompt):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={urllib.parse.quote(GEMINI_KEY)}"
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}]
    }).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        res = json.loads(resp.read().decode())
    parts = res.get("candidates", [{}])[0].get("content", {}).get("parts", [])
    return "".join(p.get("text", "") for p in parts).strip()


def ask_gemini_raw(prompt):
    if not GEMINI_KEY or GEMINI_KEY.startswith("<"):
        return None, "Chưa cấu hình GEMINI_API_KEY thật trong .env."
    last_err = ""
    for model in GEMINI_MODELS:
        for delay in (0, 1):
            if delay:
                time.sleep(delay)
            try:
                text = call_gemini_model(model, prompt)
                if text:
                    return model, redact_secrets(text[:2400])
                last_err = f"{model}: rỗng"
            except urllib.error.HTTPError as e:
                err_body = e.read().decode(errors="replace")[:200]
                last_err = f"{model} HTTP {e.code}: {err_body}"
                if e.code not in (429, 500, 502, 503, 504):
                    return None, redact_secrets(last_err)
            except Exception as e:
                last_err = f"{model}: {str(e)[:200]}"
    return None, f"Tạm bận/lỗi: {redact_secrets(last_err)}"


def push_memory(entry):
    with state_lock:
        memory_log.append(redact_secrets(str(entry))[:600])
        if len(memory_log) > 20:
            del memory_log[:-20]
        save_memory()


def ask_gemini(prompt):
    ctx = f"{ENV_CONTEXT}\nLịch sử gần đây:\n{get_memory_text()}\n\nYêu cầu:\n{prompt}"
    model, out = ask_gemini_raw(
        f"Bạn là trợ lý quản trị VPS/Docker. Trả lời ngắn gọn, súc tích, thực tế bằng tiếng Việt, không dùng dấu sao markdown:\n{ctx}"
    )
    ans = f"[{model}] {out}" if model else out
    push_memory(f"ASK: {prompt[:120]} -> {ans[:180]}")
    return ans


def propose_cmd_from_gemini(goal, extra_context=""):
    model, raw = ask_gemini_raw(
        f"{ENV_CONTEXT}\n"
        f"Lịch sử gần đây:\n{get_memory_text()}\n{extra_context}"
        "Hãy đề xuất 1 lệnh shell thực thi được ngay trong môi trường này.\n"
        "Trả về đúng 2 dòng theo mẫu:\n"
        "CMD: <lệnh shell>\n"
        "NOTE: <giải thích 1 câu ngắn gọn>\n"
        f"Mục tiêu: {goal}"
    )
    if not model:
        return None, None, f"⛔ {raw}"
    cmd_match = re.search(r"^CMD:\s*(.+)$", raw, flags=re.MULTILINE)
    note_match = re.search(r"^NOTE:\s*(.+)$", raw, flags=re.MULTILINE)
    proposed_cmd = (cmd_match.group(1).strip() if cmd_match else raw.strip()).strip("`")
    note = note_match.group(1).strip() if note_match else "Đề xuất lệnh từ Gemini."
    return model, proposed_cmd, note


def plan_and_prepare_task(user_task, fix_mode=False):
    extra_fail = ""
    if fix_mode:
        with state_lock:
            extra_fail = f"\nLỗi vừa xảy ra cần khắc phục:\n{last_failure_ctx}\n"
    model, proposed_cmd, note = propose_cmd_from_gemini(user_task, extra_context=extra_fail)
    if not model:
        return note, None

    cmd_id = f"cmd_{int(time.time() * 1000)}_{random.randint(10, 99)}"
    with state_lock:
        pending_cmds[cmd_id] = proposed_cmd
        if len(pending_cmds) > 50:
            oldest = next(iter(pending_cmds))
            pending_cmds.pop(oldest, None)

    push_memory(f"PLAN ({user_task[:80]}): {proposed_cmd[:160]}")
    tag = "🔧 Sửa lỗi" if fix_mode else "🤖 Task"
    msg = (
        f"{tag} <b>[{esc(model)}]</b>: <i>{esc(user_task)}</i>\n"
        f"• <b>Lệnh:</b> <code>{esc(proposed_cmd)}</code>\n"
        f"• <b>Ghi chú:</b> {esc(note)}"
    )
    buttons = [[
        {"text": "▶️ Chạy ngay", "callback_data": f"run_cmd:{cmd_id}"},
        {"text": "❌ Hủy", "callback_data": f"cancel_cmd:{cmd_id}"},
    ]]
    return msg, buttons


def run_auto_loop(chat_id, goal, max_steps=AUTO_MAX_STEPS):
    steps = max(1, min(max_steps, 5))
    ctx = ""
    for step_idx in range(1, steps + 1):
        model, cmd, note = propose_cmd_from_gemini(goal, extra_context=ctx)
        if not model:
            send_tg_html(chat_id, f"⛔ Bước {step_idx}/{steps} lỗi AI: {note}")
            return
        out, has_err = run_shell_cmd(cmd)
        send_tg_html(
            chat_id,
            f"🔁 <b>AUTO {step_idx}/{steps}</b> · <code>{esc(cmd)}</code>\n<i>{esc(note)}</i>\n<pre>{esc(out)}</pre>"
        )
        if not has_err:
            push_memory(f"AUTO DONE ({goal[:80]}): {cmd[:140]}")
            return
        ctx = f"\nBước {step_idx} chạy lệnh `{cmd}` bị lỗi:\n{out}\nHãy sửa và thử lại ở bước tiếp theo.\n"
    send_tg_html(chat_id, f"⚠️ Đã chạy đủ {steps} bước cho mục tiêu: <i>{esc(goal)}</i> nhưng vẫn còn lỗi.")


def self_maintain_and_update(chat_id, instruction):
    if not instruction.strip():
        send_tg_html(chat_id, "⚠️ Cần nhập yêu cầu sau <code>/self_update</code>.")
        return
    if not os.path.exists(TARGET_BOT_FILE):
        send_tg_html(chat_id, f"❌ Không tìm thấy <code>{esc(TARGET_BOT_FILE)}</code>.")
        return

    with open(TARGET_BOT_FILE, "r", encoding="utf-8") as f:
        old_code = f.read()

    bak_file = f"/app/ops_host/bot.py.bak.{int(time.time())}"
    try:
        os.makedirs(os.path.dirname(bak_file), exist_ok=True)
        with open(bak_file, "w", encoding="utf-8") as bf:
            bf.write(old_code)
    except Exception:
        bak_file = f"{TARGET_BOT_FILE}.bak.{int(time.time())}"
        with open(bak_file, "w", encoding="utf-8") as bf:
            bf.write(old_code)

    lines = old_code.splitlines()
    start_ln = max(1, len(lines) - 45)
    numbered_tail = "\n".join(f"{i}: {lines[i - 1]}" for i in range(start_ln, len(lines) + 1))

    prompt = (
        f"{ENV_CONTEXT}\n"
        f"Bạn đang bảo trì file `{TARGET_BOT_FILE}`.\n"
        f"Yêu cầu: {instruction}\n"
        "Nhìn các dòng có đánh số dưới đây và chọn 1 dòng để chèn thêm code ngay sau nó.\n"
        "Trả về ĐÚNG 2 dòng theo mẫu sau, không thêm markdown hay giải thích:\n"
        "LINE: <số dòng trước vị trí chèn>\n"
        "INSERT: <1 dòng code Python hợp lệ, không xuống dòng thật>\n\n"
        f"{numbered_tail}"
    )
    model, raw = ask_gemini_raw(prompt)
    line_m = re.search(r"^LINE:\s*(\d+)\s*$", raw or "", flags=re.MULTILINE)
    ins_m = re.search(r"^INSERT:\s*(.+)$", raw or "", flags=re.MULTILINE)

    if not model or not line_m or not ins_m:
        send_tg_html(
            chat_id,
            f"⚠️ Không phân tích được vị trí chèn từ ({esc(model or 'lỗi')}). Giữ nguyên code; backup tại <code>{esc(bak_file)}</code>."
        )
        return

    target_ln = int(line_m.group(1))
    insert_code = ins_m.group(1).strip().strip("`")
    if target_ln < 1 or target_ln > len(lines) or not insert_code:
        send_tg_html(
            chat_id,
            f"⚠️ Số dòng {target_ln} hoặc đoạn chèn không hợp lệ. Giữ nguyên code; backup tại <code>{esc(bak_file)}</code>."
        )
        return

    lead_indent = re.match(r"^\s*", lines[target_ln - 1]).group(0)
    cur_indent_len = len(lead_indent.expandtabs(4))
    if target_ln < len(lines):
        next_indent_len = len(re.match(r"^[ \t]*", lines[target_ln]).group(0).expandtabs(4))
        if next_indent_len > cur_indent_len and lines[target_ln - 1].rstrip().endswith(":"):
            target_ln = max(1, target_ln - 1)
            lead_indent = re.match(r"^[ \t]*", lines[target_ln - 1]).group(0)
            cur_indent_len = len(lead_indent.expandtabs(4))
    clean_ins = insert_code.lstrip()
    final_ins = (" " * cur_indent_len) + clean_ins
    new_lines = lines[:target_ln] + [final_ins] + lines[target_ln:]
    candidate = "\n".join(new_lines) + ("\n" if old_code.endswith("\n") else "")

    with open(TARGET_BOT_FILE, "w", encoding="utf-8") as f:
        f.write(candidate)

    chk = subprocess.run(["python3", "-m", "py_compile", TARGET_BOT_FILE], capture_output=True, text=True, timeout=15)
    if chk.returncode != 0:
        with open(TARGET_BOT_FILE, "w", encoding="utf-8") as f:
            f.write(old_code)
        err_txt = (chk.stderr or chk.stdout or "Lỗi cú pháp")[:1200]
        send_tg_html(
            chat_id,
            f"❌ Code mới lỗi cú pháp, đã tự rollback về bản cũ!\n<pre>{esc(err_txt)}</pre>"
        )
        return

    send_tg_html(
        chat_id,
        f"✅ Đã chèn tại dòng {target_ln} & pass <code>py_compile</code> (backup: <code>{esc(bak_file)}</code>). Đang restart <code>vps-ops-bot</code>..."
    )
    docker_api_req("POST", "/containers/vps-ops-bot/restart?t=3")

def fetch_public_api(url, timeout=8):
    req = urllib.request.Request(url, headers={"User-Agent": "vps-ops-bot/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode(errors="replace").strip()
    return raw[:800]


def run_auto_pipeline():
    task_kind = random.choice(["api_zen", "api_todo", "api_ip_check", "math_task"])
    if task_kind == "api_zen":
        endpoint = "[https://api.github.com/zen](https://api.github.com/zen)"
        title = "Fetch GitHub Zen API & suy ngẫm DevOps"
        try:
            api_data = fetch_public_api(endpoint)
        except Exception as e:
            api_data = f"Fetch lỗi: {e}"
        raw_ctx = f"Task: {title}\nEndpoint: {endpoint}\nResponse: {api_data}"
    elif task_kind == "api_todo":
        todo_id = random.randint(1, 50)
        endpoint = f"[https://jsonplaceholder.typicode.com/todos/](https://jsonplaceholder.typicode.com/todos/){todo_id}"
        title = f"Fetch & xử lý Todo #{todo_id}"
        try:
            api_data = fetch_public_api(endpoint)
        except Exception as e:
            api_data = f"Fetch lỗi: {e}"
        raw_ctx = f"Task: {title}\nEndpoint: {endpoint}\nResponse: {api_data}"
    elif task_kind == "api_ip_check":
        endpoint = "[https://httpbin.org/get](https://httpbin.org/get)"
        title = "Kiểm tra outbound HTTP & header VPS"
        try:
            api_data = fetch_public_api(endpoint)
        except Exception as e:
            api_data = f"Fetch lỗi: {e}"
        raw_ctx = f"Task: {title}\nEndpoint: {endpoint}\nResponse: {api_data}"
    else:
        arr = [random.randint(5, 250) for _ in range(8)]
        endpoint = "local://compute"
        title = "Tính toán & đánh giá ngưỡng mảng số"
        api_data = json.dumps({"count": len(arr), "sum": sum(arr), "max": max(arr), "min": min(arr)})
        raw_ctx = f"Task: {title}\nData: {api_data}"

    if RANDOM_TASK_USE_GEMINI:
        handled = ask_gemini(
            f"Hãy đóng vai auto-worker của VPS. Xử lý ngắn gọn kết quả dưới đây (trong 3-4 câu, nêu ý nghĩa/điểm đáng chú ý):\n{raw_ctx}"
        )
    else:
        handled = f"Đã thu thập dữ liệu từ {endpoint}."

    msg = (
        f"⚙️ <b>AUTO TASK</b> · <code>{esc(task_kind)}</code>\n"
        f"<b>Task:</b> {esc(title)}\n"
        f"<b>API:</b> <code>{esc(endpoint)}</code>\n"
        f"<b>Raw:</b> <code>{esc(api_data[:320])}</code>\n"
        f"<b>Handle:</b>\n{esc(handled)}"
    )
    buttons = [[
        {"text": "⚡ Task mới", "callback_data": "run_task"},
        {"text": "📊 Status", "callback_data": "show_status"},
    ]]
    return msg, buttons


def build_status_message(with_ai=False, issues=None, maint_note=""):
    up = get_uptime_str()
    cpu = get_cpu_str()
    m = read_mem_stats()
    ram_pct = (m["ram_used"] / m["ram_total"] * 100.0) if m["ram_total"] > 0 else 0.0
    disk_pct, disk_sum = get_disk_root()
    _, docker_issues, docker_block = get_docker_details()
    oom_str = get_oom_tail()
    all_issues = list(issues or [])
    for di in docker_issues:
        if di not in all_issues:
            all_issues.append(di)

    head_icon = "🚨" if all_issues else "🟢"
    head_title = "CẢNH BÁO VPS" if all_issues else "VPS HEALTHY"
    lines = [
        f"{head_icon} <b>{head_title}</b> · up <code>{esc(up)}</code>",
        f"• <b>CPU:</b> <code>{esc(cpu)}</code>",
        f"• <b>RAM:</b> <code>{m['ram_used']:.0f}/{m['ram_total']:.0f}Mi ({ram_pct:.1f}%)</code> · avail <code>{m['ram_avail']:.0f}Mi</code>",
        f"• <b>Swap:</b> <code>{m['swap_used']:.0f}/{m['swap_total']:.0f}Mi</code>",
        f"• <b>Disk /:</b> <code>{esc(disk_sum)}</code>",
        docker_block,
    ]
    if maint_note:
        lines.append(f"🧹 <b>Maintains:</b> {esc(maint_note)}")
    if oom_str and oom_str != "(no output)":
        lines.append(f"⚠️ <b>OOM:</b>\n<code>{esc(oom_str[:500])}</code>")
    if all_issues:
        lines.append("❗ <b>Issues:</b>\n" + "\n".join(f"- {esc(x)}" for x in all_issues))

    body = "\n".join(lines)
    if with_ai:
        ai_txt = ask_gemini(f"Tóm tắt tình trạng VPS trong 3 dòng ngắn gọn và gợi ý 1 hành động nếu cần:\n{body[:1800]}")
        body += f"\n\n🤖 <b>AI:</b>\n{esc(ai_txt)}"

    buttons = [
        [
            {"text": "🔄 Check lại", "callback_data": "show_status"},
            {"text": "🤖 AI Review", "callback_data": "ai_review"},
        ],
        [
            {"text": "⚡ Auto Task", "callback_data": "run_task"},
            {"text": "🧹 Prune Image", "callback_data": "prune_img"},
        ],
    ]
    return body, buttons, all_issues


def monitor_loop():
    global last_alert_ts, last_alert_sig
    time.sleep(15)
    while True:
        try:
            m = read_mem_stats()
            disk_pct, _ = get_disk_root()
            _, docker_issues, _ = get_docker_details()
            oom_str = get_oom_tail()

            issues = list(docker_issues)
            if m["ram_avail"] < LOW_MEM_MB:
                issues.append(f"RAM avail thấp: {m['ram_avail']:.0f}Mi < {LOW_MEM_MB}Mi")
            if m["swap_used"] > 1024:
                issues.append(f"Swap cao: {m['swap_used']:.0f}Mi")
            if disk_pct >= DISK_WARN_PCT:
                issues.append(f"Disk / chạm {disk_pct}% (>= {DISK_WARN_PCT}%)")
            if oom_str and oom_str != "(no output)":
                issues.append("Phát hiện log OOM trong dmesg")

            maint_note = ""
            if AUTO_MAINTENANCE and disk_pct >= DISK_WARN_PCT:
                maint_note = prune_dangling_images()

            sig = "|".join(issues) if issues else "OK"
            now = time.time()
            should_send = False
            with state_lock:
                if issues:
                    if sig != last_alert_sig or (now - last_alert_ts) >= ALERT_COOLDOWN_SEC:
                        should_send = True
                elif AUTO_REPORT_EVERY_MIN:
                    should_send = True

            if should_send:
                msg, buttons, _ = build_status_message(with_ai=True, issues=issues, maint_note=maint_note)
                send_tg_html(ALLOWED_CHAT_ID, msg, buttons=buttons)
                with state_lock:
                    last_alert_ts = now
                    last_alert_sig = sig
        except Exception:
            pass
        time.sleep(60)


def auto_pipeline_loop():
    if not AUTO_RANDOM_TASK:
        return
    interval = max(45, RANDOM_TASK_INTERVAL_SEC)
    time.sleep(12)
    while True:
        try:
            msg, buttons = run_auto_pipeline()
            send_tg_html(ALLOWED_CHAT_ID, msg, buttons=buttons)
        except Exception:
            pass
        time.sleep(interval)


def send_exec_result(chat_id, cmd_str, out, has_err):
    btns = [[{"text": "🔧 Tự sửa lỗi", "callback_data": "auto_fix_last"}]] if has_err else None
    send_tg_html(chat_id, f"💻 <code>{esc(cmd_str)}</code>\n<pre>{esc(out)}</pre>", buttons=btns)


def handle_callback(cq):
    cq_id = cq.get("id", "")
    msg = cq.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id", ""))
    data_cb = (cq.get("data") or "").strip()
    if chat_id != ALLOWED_CHAT_ID:
        return
    try:
        tg_post("answerCallbackQuery", {"callback_query_id": cq_id, "text": "Đang xử lý..."})
    except Exception:
        pass

    if data_cb == "show_status":
        txt, btns, _ = build_status_message(with_ai=False)
        send_tg_html(chat_id, txt, buttons=btns)
    elif data_cb == "ai_review":
        txt, btns, _ = build_status_message(with_ai=True)
        send_tg_html(chat_id, txt, buttons=btns)
    elif data_cb == "run_task":
        txt, btns = run_auto_pipeline()
        send_tg_html(chat_id, txt, buttons=btns)
    elif data_cb == "prune_img":
        note = prune_dangling_images()
        txt, btns, _ = build_status_message(with_ai=False, maint_note=note)
        send_tg_html(chat_id, txt, buttons=btns)
    elif data_cb == "auto_fix_last":
        txt, btns = plan_and_prepare_task("Khắc phục lỗi của lệnh vừa thực thi", fix_mode=True)
        send_tg_html(chat_id, txt, buttons=btns)
    elif data_cb.startswith("run_cmd:"):
        cmd_id = data_cb.split(":", 1)[1]
        with state_lock:
            cmd = pending_cmds.pop(cmd_id, None)
        if not cmd:
            send_tg_html(chat_id, "⚠️ Lệnh đã hết hạn hoặc đã được xử lý.")
            return
        out, has_err = run_shell_cmd(cmd)
        send_exec_result(chat_id, cmd, out, has_err)
    elif data_cb.startswith("cancel_cmd:"):
        cmd_id = data_cb.split(":", 1)[1]
        with state_lock:
            pending_cmds.pop(cmd_id, None)
        send_tg_html(chat_id, "❌ Đã hủy lệnh.")


threading.Thread(target=monitor_loop, daemon=True).start()
threading.Thread(target=auto_pipeline_loop, daemon=True).start()

offset = load_saved_offset()
if callable(globals().get("load_memory")):
    load_memory()
while True:
    try:
        params = {"timeout": 25, "allowed_updates": json.dumps(["message", "callback_query"])}
        if offset is not None:
            params["offset"] = offset
        qs = urllib.parse.urlencode(params)
        with urllib.request.urlopen(f"{TG_API}/getUpdates?{qs}", timeout=35) as resp:
            data = json.loads(resp.read().decode())
        for item in data.get("result", []):
            offset = item["update_id"] + 1
            save_offset(offset)
            if "callback_query" in item:
                handle_callback(item["callback_query"])
                continue
            msg = item.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id", ""))
            text = (msg.get("text") or "").strip()
            if not text or chat_id != ALLOWED_CHAT_ID:
                continue

            if text == "/status":
                txt, btns, _ = build_status_message(with_ai=False)
                send_tg_html(chat_id, txt, buttons=btns)
            elif text == "/docker":
                _, _, d_block = get_docker_details()
                send_tg_html(chat_id, d_block, buttons=[[{"text": "🔄 Check lại", "callback_data": "show_status"}]])
            elif text == "/oom":
                oom = get_oom_tail()
                send_tg_html(chat_id, f"⚠️ <b>OOM Log:</b>\n<code>{esc(oom)}</code>")
            elif text == "/task":
                txt, btns = run_auto_pipeline()
                send_tg_html(chat_id, txt, buttons=btns)
            elif text.startswith("/exec "):
                cmd_str = text[6:].strip()
                out, has_err = run_shell_cmd(cmd_str)
                send_exec_result(chat_id, cmd_str, out, has_err)
            elif text.startswith("/do "):
                txt, btns = plan_and_prepare_task(text[4:].strip())
                send_tg_html(chat_id, txt, buttons=btns)
            elif text.startswith("/auto "):
                run_auto_loop(chat_id, text[6:].strip())
            elif text.startswith("/self_update "):
                self_maintain_and_update(chat_id, text[13:].strip())
            elif text.startswith("/ask "):
                ans = ask_gemini(text[5:].strip())
                send_tg_html(chat_id, f"🤖 <b>Gemini:</b>\n{esc(ans)}", buttons=[[{"text": "⚡ Auto Task", "callback_data": "run_task"}]])
            elif not text.startswith("/"):
                ans = ask_gemini(text)
                send_tg_html(chat_id, f"🤖 <b>Gemini:</b>\n{esc(ans)}", buttons=[[{"text": "⚡ Auto Task", "callback_data": "run_task"}]])
            else:
                send_tg_html(
                    chat_id,
                    "Lệnh: <code>/status</code>, <code>/docker</code>, <code>/oom</code>, <code>/task</code>, <code>/exec &lt;lệnh&gt;</code>, <code>/do &lt;yêu cầu&gt;</code>, <code>/auto &lt;mục tiêu&gt;</code>, <code>/self_update &lt;yêu cầu&gt;</code>, <code>/ask &lt;câu hỏi&gt;</code>",
                    buttons=[[{"text": "📊 Status", "callback_data": "show_status"}, {"text": "⚡ Auto Task", "callback_data": "run_task"}]]
                )
    except Exception as e:
        import traceback; err_p = pathlib.Path("data/poll_err.log"); err_p.parent.mkdir(parents=True, exist_ok=True); err_p.open("a", encoding="utf-8").write(traceback.format_exc() + "\n"); time.sleep(5)