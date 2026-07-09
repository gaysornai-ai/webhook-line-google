# LINE Webhook + Google OAuth Redirect

โปรเจค FastAPI สำหรับ LINE Messaging API Webhook + Google OAuth Callback
Deploy ไปที่ Render Free Tier — URL ถาวร ไม่เปลี่ยนแม้ปิดเครื่อง

## Deploy ไป Render

1. **Push ไป GitHub**:
   ```bash
   cd webhook-line-google
   git init
   git add .
   git commit -m "Initial commit"
   # สร้าง repo บน github.com แล้ว:
   git remote add origin https://github.com/YOUR_USER/YOUR_REPO.git
   git push -u origin main
   ```

2. **สร้าง Service บน Render**:
   - ไปที่ https://dashboard.render.com
   - คลิก **New + → Web Service**
   - เชื่อมต่อ GitHub repo
   - Render จะอ่าน `render.yaml` อัตโนมัติ
   - ตั้งค่า **Plan: Free**
   - คลิก **Create Web Service**

3. **รอ Deploy (2-3 นาที)** → ได้ URL:
   ```
   https://webhook-line-google.onrender.com
   ```

## ตั้งค่า LINE Messaging API

- **Webhook URL**: `https://webhook-line-google.onrender.com/webhook`
- ไปที่ LINE Developers Console → Messaging API → Webhook settings
- ใส่ URL แล้วกด Verify (ควรได้ 200 OK)

## ตั้งค่า Google OAuth

- **Authorized redirect URIs**: `https://webhook-line-google.onrender.com/oauth2callback`
- **Authorized JavaScript origins**: `https://webhook-line-google.onrender.com`

## ตั้งค่า Environment Variables บน Render

ไปที่ Dashboard → Web Service → Environment และใส่:

| Key | Value |
|-----|-------|
| `LINE_CHANNEL_ID` | Channel ID จาก LINE Developers Console |
| `LINE_CHANNEL_SECRET` | Channel Secret |
| `LINE_CHANNEL_ACCESS_TOKEN` | Channel Access Token (Long-lived) |
| `LINE_DISABLE_SIGNATURE_VERIFY` | `true` (ตอนทดสอบ) หรือ `false` (ตอนใช้งานจริง) |
| `LINE_REPLY_PREFIX` | ข้อความที่ตอบกลับ (เช่น `คุณพิมพ์ว่า: `) |
| `GOOGLE_CLIENT_ID` | Client ID จาก Google Cloud Console |
| `GOOGLE_CLIENT_SECRET` | Client Secret |

## ทดสอบ Local

```bash
pip install -r requirements.txt
uvicorn main:app --reload --port 8080
# เปิด http://localhost:8080
```