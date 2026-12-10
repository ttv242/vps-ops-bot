# VPS Ops Bot

Bot Telegram hỗ trợ giám sát tài nguyên, điều phối tác vụ tự động và vận hành VPS qua `bot.py`.

## Tính năng chính

- **Giám sát & cảnh báo:** Theo dõi RAM thấp (`LOW_MEM_MB`), đĩa (`DISK_WARN_PCT`), giãn cách cảnh báo (`ALERT_COOLDOWN_SEC`) và báo cáo tự động.
- **Tác vụ & AI:** Hỏi đáp/thực thi qua Gemini (`GEMINI_API_KEY`), chạy lệnh vận hành, kiểm tra trạng thái và quản lý container/dịch vụ.
- **Triển khai linh hoạt:** Chạy qua `systemd` trên VPS, `docker-compose.yml` (`mem_limit: 128m`, `memswap_limit: 256m`), hoặc test trên Termux.

## Cấu trúc thư mục

- `bot.py`: Mã nguồn chính (polling, giám sát, xử lý lệnh).
- `docker-compose.yml`: Cấu hình container (`python:3.12-slim`).
- `.env-example`: File cấu hình mẫu.
- `.env`: Biến môi trường thực tế (bị ignore).
- `data/`: Trạng thái (`last_update_id.txt`, `memory_log.json`) và log (`poll_err.log`).

## Biến môi trường

| Biến | Ý nghĩa |
| :--- | :--- |
| `TELEGRAM_BOT_TOKEN` | Token bot Telegram |
| `TELEGRAM_CHAT_ID` | Chat ID nhận báo cáo/cảnh báo mặc định |
| `ALLOWED_CHAT_ID` | Chat ID được phép điều khiển bot |
| `GEMINI_API_KEY` | API key tích hợp Gemini |
| `AUTO_REPORT_EVERY_MINUTE` | Báo cáo mỗi phút (`0` hoặc `1`) |
| `AUTO_RANDOM_TASK` | Tác vụ ngẫu nhiên tự động (`0` hoặc `1`) |
| `AUTO_MAINTENANCE` | Chế độ bảo trì tự động (`0` hoặc `1`) |
| `RANDOM_TASK_INTERVAL_SEC` | Chu kỳ tác vụ ngẫu nhiên (giây) |
| `RANDOM_TASK_USE_GEMINI` | Cho phép tác vụ tự động dùng Gemini |
| `AUTO_MAX_STEPS` | Số bước xử lý tự động tối đa |
| `LOW_MEM_MB` | Ngưỡng cảnh báo RAM khả dụng thấp (MB) |
| `DISK_WARN_PCT` | Ngưỡng cảnh báo dung lượng đĩa (%) |
| `ALERT_COOLDOWN_SEC` | Thời gian giãn cách cảnh báo trùng (giây) |
| `BOT_MEMORY_FILE` | Đường dẫn file bộ nhớ/lịch sử bot |
| `BOT_OFFSET_FILE` | Đường dẫn file lưu `offset` của `getUpdates` |
| `TARGET_BOT_FILE` | Đường dẫn file `bot.py` đích |

## Câu lệnh bot

- **Trạng thái & vận hành:** `/status`, `/vps`, `/docker`, `/prune`, `/restart`, `/self_update`
- **Tác vụ & tự động hóa:** `/task`, `/auto`, `/do`, `/run`, `/pre`, `/exec`, `/sh`, `/code`
- **Tra cứu & AI:** `/ask`, `/get`

## Scripts thao tác nhanh (`scripts/`)

Thay vì gõ lệnh dài, gọi trực tiếp file script trong `scripts/` qua `/exec ./scripts/<ten-file>.sh` hoặc chạy trên shell:

| File script | Công dụng |
| :--- | :--- |
| `scripts/check-health.sh` | Xem uptime, load, RAM, đĩa `/` và trạng thái `vps-ops-bot.service` |
| `scripts/check-docker.sh` | Liệt kê container và dung lượng Docker |
| `scripts/check-oom.sh` | Lọc log OOM/killed process gần nhất từ `dmesg` |
| `scripts/restart-bot.sh` | Khởi động lại `vps-ops-bot.service` và xem trạng thái |
| `scripts/tail-bot-logs.sh` | Xem 50 dòng log gần nhất của `vps-ops-bot.service` |
| `scripts/prune-docker-safe.sh` | Dọn container đã dừng và image dangling |
| `scripts/run-termux-test.sh` | Chạy thử `bot.py` nền trên Termux kèm log vào `data/` |
| `scripts/stop-termux-test.sh` | Dừng tiến trình `bot.py` đang chạy trên Termux |

## Hướng dẫn sử dụng

### 1. Cấu hình `.env`

```bash
cd /root/vps-ops-bot
cp .env-example .env
chmod 600 .env
```

### 2. Chạy bằng `systemd` trên VPS

```bash
systemctl enable --now vps-ops-bot.service
systemctl status vps-ops-bot.service --no-pager
journalctl -u vps-ops-bot.service -n 50 --no-pager
```

### 3. Chạy bằng Docker Compose

```bash
cd /root/vps-ops-bot
docker compose up -d
docker compose logs -f
```

### 4. Chạy thử trên Termux

Trỏ `BOT_MEMORY_FILE`, `BOT_OFFSET_FILE`, `TARGET_BOT_FILE` về `~/vps-ops-bot/...`, sau đó chạy:

```bash
cd ~/vps-ops-bot && mkdir -p data
set -a && . ./.env && set +a
nohup python3 -u bot.py > data/bot.log 2>&1 &
tail -f data/poll_err.log
```

## Xử lý sự cố thường gặp

- **`HTTP Error 409: Conflict`:** Dùng chung 1 `TELEGRAM_BOT_TOKEN` long-polling ở nhiều nơi (VPS + Termux). Chỉ giữ 1 instance cho mỗi token hoặc dùng bot token riêng khi test.
- **Bot không phản hồi:** Kiểm tra `ALLOWED_CHAT_ID` / `TELEGRAM_CHAT_ID` và xem log tại `journalctl -u vps-ops-bot.service` hoặc `data/poll_err.log`.
