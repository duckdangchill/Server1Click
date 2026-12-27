# Server 1 Chạm (Server1Click)

Ứng dụng desktop nhẹ cho **Linux** giúp bật, tắt, khởi động lại và theo dõi log các server local chỉ bằng một click — không cần mở nhiều cửa sổ terminal.

## Tính năng nổi bật

- **Bật / Tắt / Khởi động lại 1 chạm:** Hỗ trợ tự nhận diện lệnh chạy, cổng và URL khi chọn thư mục dự án (Node.js, Python...).
- **Giao diện siêu nhẹ, không nhấp nháy:** Bản `app_ctk.py` vẽ trực tiếp trên một Canvas duy nhất (mượt trên cả GNOME Wayland/XWayland), chỉ cần Tkinter có sẵn và `Pillow` để hiển thị icon.
- **Tự nạp đúng `PATH` người dùng (hỗ trợ `nvm`, `fnm`, `volta`, `mise`, `pyenv`, `bun`...):** Kể cả khi mở app từ icon menu ứng dụng (`.desktop`), app vẫn nhận đúng phiên bản Node.js / Python như khi chạy trong terminal.
- **Quản lý tiến trình chặt chẽ trên Linux:**
  - Chống nhận nhầm PID cũ (PID reuse) bằng `starttime` từ `/proc`.
  - Đóng app có thể chọn **tắt hết** hoặc **để server chạy nền**; mở lại app sẽ tự nhận lại trạng thái đang chạy.
  - Tắt được cả server chạy nền không có lệnh tắt riêng bằng cách tìm đúng tiến trình (cùng user) đang nghe trên cổng.
  - Tự bật lại khi server crash (tùy chọn, tối đa 5 lần, tự hủy nếu bấm tắt).
- **Tiện ích hằng ngày:** Ghim thẻ, tìm kiếm không phân biệt dấu tiếng Việt, xem/sao chép/xóa log thời gian thực, biến môi trường riêng cho từng thẻ, xuất/nhập cấu hình.
- **Lưu cấu hình an toàn:** Dữ liệu lưu tại `~/.config/server-1-cham/` với quyền `0700` / `0600` và ghi atomic. Nếu file cấu hình hỏng, app tự sao lưu sang `servers.json.hong` mà không ghi đè mất dữ liệu gốc.

## Yêu cầu hệ thống

- **Hệ điều hành:** Linux (sử dụng `/proc`, `bash` và `xdg-open`)
- **Python 3** kèm `python3-tk` (Tkinter) và `python3-venv`

## Cài đặt & Chạy nhanh

### Cách 1: Cài icon vào menu ứng dụng (khuyên dùng)
```bash
git clone https://github.com/duckdangchill/Server1Click.git
cd Server1Click
bash cai-dat.sh
```
Script tự tạo môi trường Python riêng tại `~/.local/share/server-1-cham/venv` (không đụng Python hệ thống, không cần `sudo`), cài `Pillow` và tạo lối tắt **Server 1 Chạm** trong menu ứng dụng.

> **Lưu ý:** Lối tắt `.desktop` trỏ trực tiếp vào thư mục repo vừa clone, nên hãy giữ cố định vị trí thư mục này sau khi cài.

### Cách 2: Chạy trực tiếp từ terminal
```bash
pip install -r requirements.txt
python3 app_ctk.py
```
Nếu không muốn cài thêm `Pillow`, có thể chạy bản Tkinter thuần (cùng lõi, cùng danh sách thẻ):
```bash
python3 app.py
```

## Hướng dẫn nhanh

1. Bấm **＋ Thêm server**, chọn thư mục dự án — app sẽ tự gợi ý lệnh chạy, cổng và URL nếu nhận diện được.
2. Điền thêm **Lệnh tắt riêng** hoặc **Biến môi trường** (`KEY=VALUE`, mỗi dòng một biến) nếu cần.
3. Bấm **BẬT** để chạy server và theo dõi log trực tiếp; bấm **Mở web** để mở URL trong trình duyệt.

## Khắc phục sự cố thường gặp

- **Thiếu Tkinter (`No module named 'tkinter'`):** Cài thêm gói `python3-tk` theo bản phân phối (ví dụ Ubuntu/Debian: `sudo apt install python3-tk`).
- **Muốn ép một phiên bản Node/Python riêng cho từng thẻ:** Ghi trực tiếp đường dẫn thực thi vào ô *Lệnh chạy* (ví dụ `/path/to/node server.js`) hoặc đặt `PATH=...` trong ô *Biến môi trường* của thẻ đó.

## Kiểm thử

Bộ test tự động dùng thư mục cấu hình tạm, không ảnh hưởng dữ liệu thật trong `~/.config/server-1-cham`:

```bash
python3 app.py --selftest
python3 -m unittest -v test_app.py
```
