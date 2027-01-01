# cloud-status-watch

เครื่องมือส่วนตัวสำหรับเฝ้าสถานะ **สาธารณะ** ของ Microsoft 365, Outlook.com, Azure, AWS และ Claude
แล้วแจ้งเตือนเข้า Discord เมื่อมี incident ใหม่ สถานะเปลี่ยน หรือ incident ปิด

- รันบน GitHub Actions ทุก 10 นาที ไม่ต้องมีเซิร์ฟเวอร์
- ใช้ Python standard library อย่างเดียว ไม่ต้องติดตั้ง package
- ไม่ใช้ API key ของ vendor ใด ๆ อ่านเฉพาะหน้าสถานะที่เปิดให้ทุกคนดู
- เก็บ log เป็นไฟล์ JSONL ใน repo นี้เอง ไม่ต้องมี database

## แหล่งข้อมูล

| รหัสใน log | แหล่ง | URL | หมายเหตุ |
|---|---|---|---|
| `ms_json` | Microsoft 365 (JSON) | `https://status.cloud.microsoft/api/posts/mac` | แหล่งหลัก ให้ชื่อ incident |
| `ms_rss` | Microsoft 365 (RSS) | `https://status.cloud.microsoft/api/feed/mac` | ใช้คู่กับ JSON และเทียบกัน |
| `ms_consumer` | Outlook.com, OneDrive ฯลฯ | `https://status.cloud.microsoft/api/posts/m365Consumer` | หนึ่งแถวต่อหนึ่งบริการ แถว "Microsoft 365 (Consumer)" รวมเหตุของหลายบริการ |
| `azure` | Azure Status | `https://rssfeed.azure.status.microsoft/en-us/status/feed/` | feed ว่าง = ไม่มีเหตุ |
| `aws` | AWS Health | `https://status.aws.amazon.com/rss/all.rss` | ทุก region ทุกบริการ |
| `claude` | Claude Status | `https://status.claude.com/history.rss` | ติดตามราย incident แจ้งทุก incident รอบแรกบันทึกโดยไม่แจ้งย้อนหลัง |
| `upenn` | Microsoft 365 admin center ผ่าน UPenn | ดูใน `watch.py` | สำเนาประกาศจาก admin center ของ tenant อื่น (บุคคลที่สาม) ดึงทุก 30 นาที ดูหัวข้อด้านล่าง |

`ms_json` กับ `ms_rss` ถูกรวมเป็นเหตุการณ์เดียวชื่อ `ms365` เพื่อไม่ให้แจ้งซ้ำ

## Microsoft 365 ผ่าน admin center (หน้า UPenn)

หน้าสถานะสาธารณะของ Microsoft 365 ฝั่งองค์กรถูก update เฉพาะช่วงที่ผู้ดูแลเข้า Service health ใน admin center ไม่ได้ เหตุส่วนใหญ่จึงไม่เคยขึ้นหน้านั้น และเมื่อปิดเหตุ หน้านั้นจะกลับเป็นสถานะเปล่าโดยไม่มีประกาศปิดเหตุ

ระบบจึงอ่านหน้า UPenn ซึ่งเผยแพร่สำเนาประกาศจาก admin center ของ tenant ตัวเอง เพื่อใช้ 3 อย่าง

- **เฝ้าเป็นแหล่งประจำ** แจ้งเฉพาะรายการที่ `Classification` เป็น `incident` ของ Exchange Online, Microsoft Teams, SharePoint Online, Microsoft OneDrive และ Microsoft 365 suite รายการอื่นและ advisory บันทึก log อย่างเดียว (`skip_reason: filtered`) แก้รายชื่อได้ที่ `UPENN_SERVICES` ใน `watch.py`
- **เติม incident ID** ให้เหตุการณ์ `ms365`
- **เติมข้อมูลตอนปิดเหตุ** ของ `ms365` (Final status, ช่วงเวลาของเหตุ, เวลาปิดใน admin center)

ข้อความจากแหล่งนี้ขึ้นหัวว่า "Microsoft 365 (admin center)" และมีบรรทัดท้ายระบุที่มาเสมอ ไม่รวมกับเหตุการณ์ `ms365` จากหน้าสาธารณะ เหตุเดียวกันจึงอาจถูกแจ้งจากทั้งสองแหล่ง รอบแรกบันทึกรายการที่มีอยู่โดยไม่แจ้งย้อนหลัง และรายการที่ update ล่าสุดเก่ากว่า 24 ชั่วโมงไม่แจ้ง

## ติดตั้ง

1. **สร้าง repo** บน GitHub แล้วนำไฟล์ทั้งหมดขึ้นไป
   โฟลเดอร์ `.github` เป็นโฟลเดอร์ซ่อน ถ้าอัปโหลดผ่านหน้าเว็บให้ตรวจว่าไฟล์ `.github/workflows/watch.yml` ขึ้นไปด้วย
2. **สร้าง Discord webhook**: Server Settings → Integrations → Webhooks → New Webhook เลือก channel แล้ว Copy Webhook URL
3. **ตั้ง secret** ที่ repo: Settings → Secrets and variables → Actions → New repository secret
   - `DISCORD_WEBHOOK_URL` (จำเป็น) = URL จากข้อ 2
   - `AWS_ALERT_FILTER` (ไม่บังคับ) = ดูหัวข้อตัวกรองด้านล่าง
4. **ทดสอบรอบแรก**: แท็บ Actions → cloud-status-watch → Run workflow
   รอบแรกจะส่งข้อความ "เริ่มเฝ้าระวัง" พร้อมค่าที่อ่านได้จากแต่ละแหล่ง
5. **ตั้งเวลาจากภายนอก (แนะนำ)**
   schedule ใน `watch.yml` ไม่รับประกันว่าจะได้รัน จากข้อมูลจริงของ repo นี้ (พ.ย.–ธ.ค. 2569) ตั้งไว้ทุก 10 นาที (144 ครั้งต่อวัน) แต่ได้รันจริงราว 2–4 ครั้งต่อวัน จึงใช้ได้แค่เป็นตัวสำรอง ให้ใช้ scheduler ภายนอก (เช่น cron-job.org) สั่งรันแทน
   - สร้าง **fine-grained personal access token**: GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens
     - Repository access: **Only select repositories** → เลือก repo นี้เท่านั้น
     - Permissions: **Actions = Read and write** (ไม่ต้องให้สิทธิ์อื่น)
     - ตั้งวันหมดอายุ แล้วลงปฏิทินเตือนก่อนหมดอายุ
   - ตั้ง scheduler ให้เรียกทุก 10 นาที:
     ```
     POST https://api.github.com/repos/<owner>/<repo>/actions/workflows/watch.yml/dispatches
     Accept: application/vnd.github+json
     Authorization: Bearer <token>
     X-GitHub-Api-Version: 2022-11-28

     {"ref": "main"}
     ```
     ถ้าสำเร็จ GitHub จะตอบ `204 No Content`
   - รอบที่สั่งจากภายนอกจะแสดงในแท็บ Actions เป็น *"Manually run by <ชื่อเจ้าของ token>"* ซึ่งเป็นเรื่องปกติ ส่วนรอบจาก schedule ของ GitHub แสดงเป็น *"Scheduled"*
   - token เก็บไว้ที่ scheduler เท่านั้น ห้าม commit ลง repo ถ้า token หมดอายุหรือ scheduler หยุด ระบบจะเหลือรันแค่จาก schedule ของ GitHub วันละไม่กี่ครั้ง

Webhook URL คือกุญแจโพสต์เข้า channel ห้าม commit ลง repo

ถ้าขั้นตอน commit ใน workflow ล้มเหลวเรื่องสิทธิ์ ให้ตรวจที่ Settings → Actions → General → Workflow permissions ว่าอนุญาต Read and write

## ตัวกรองการแจ้งเตือน AWS

ระบบบันทึกรายการ AWS **ทุก region** ลง log เสมอ ตัวกรองมีผลเฉพาะการส่ง Discord

- ไม่ตั้ง `AWS_ALERT_FILTER` = แจ้งทุกรายการ
- ตั้งเป็นคำคั่นด้วย comma เช่น `ap-southeast-1,ap-southeast-7,us-east-1` = แจ้งเฉพาะรายการที่มีคำใดคำหนึ่งอยู่ใน guid, หัวข้อ หรือคำอธิบาย
- รายการของบริการแบบ global (ไม่มี region ใน guid) แจ้งเสมอ
- รายการที่เก่ากว่า 24 ชั่วโมงไม่แจ้ง และแจ้งไม่เกิน 10 รายการต่อรอบ

ตัวกรองอยู่ใน secret จึงไม่ปรากฏในโค้ดหรือ log ของ repo

## Remark เรื่องแหล่งข้อมูล

นอกจาก incident ของ vendor ระบบจะแจ้ง remark (สีเทา ⚠️) เมื่อแหล่งข้อมูลเองน่าสงสัย และแจ้งอีกครั้ง (🟢) เมื่อกลับมาปกติ

| รหัส | ความหมาย | แจ้งเมื่อ |
|---|---|---|
| `blocked` | HTTP 401/403/429 อาจโดน block หรือจำกัดอัตรา | เกิดติดกัน 2 รอบ |
| `http_error` | เซิร์ฟเวอร์ต้นทางตอบ error อื่น | เกิดติดกัน 2 รอบ |
| `network` | เชื่อมต่อไม่ได้หรือหมดเวลา | เกิดติดกัน 2 รอบ |
| `parse` | อ่าน JSON/XML ไม่ได้ | ทันที |
| `shape` | อ่านได้แต่ไม่มี field ที่คาดไว้ รูปแบบอาจเปลี่ยน | ทันที |
| `mismatch_status` | JSON กับ RSS ของ Microsoft 365 บอกสถานะไม่ตรงกัน | ทันที |
| `mismatch_time` | JSON กับ RSS ลงเวลา update ต่างกันเกิน 90 นาที | ทันที |
| `stale` | ยังขึ้นว่ามีเหตุ แต่ไม่มี update เกิน 6 ชั่วโมง | ทันที |
| `overdue` | เลยเวลา update ถัดไปที่ต้นทางประกาศไว้เกิน 60 นาที | ทันที |
| `format_changed` | Microsoft 365 (JSON) ตอบเป็นรายการหลายรายการ แทนที่จะเป็น object เดียวตามปกติ ระบบยังใช้รายการแรก แต่ควรเปิดดูต้นทาง | ทันที |

`stale` และ `overdue` ตรวจทั้งฝั่ง Microsoft 365 และฝั่ง consumer แยกกัน ถึงเกณฑ์ใดก่อนก็แจ้งครั้งเดียว ไม่ใช้กับ Azure, AWS และ Claude

Remark เดิมจะไม่ถูกแจ้งซ้ำทุกรอบ ระหว่างที่ remark ยังเปิดอยู่ ข้อความ incident จะมีบรรทัดท้ายบอกไว้ด้วย
ค่าเกณฑ์ทั้งหมดแก้ได้ที่ส่วนบนของ `watch.py`

## Log และ state

- `logs/events-YYYY-MM.jsonl` หนึ่งบรรทัดต่อหนึ่งเหตุการณ์ มีเวลา UTC และเวลาไทย แยกไฟล์รายเดือน
- `state/state.json` สถานะล่าสุดที่ใช้เทียบรอบถัดไป เขียนแบบ atomic (เขียนไฟล์ชั่วคราวก่อนแล้วค่อยแทนที่) ถ้ารอบรันถูกตัดกลางคัน ไฟล์จะยังเป็นฉบับเดิมที่สมบูรณ์
- ถ้า `state/state.json` อ่านไม่ได้ (ไฟล์เสีย หรือแก้ด้วยมือผิด) ระบบจะไม่หยุดเฝ้า: เก็บไฟล์เดิมไว้ที่ `state/state.json.corrupt` เริ่มนับใหม่โดยบันทึกรายการที่มีอยู่แบบไม่แจ้งย้อนหลัง และแจ้ง remark ⚠️ หนึ่งครั้งพร้อมสาเหตุ
- `state/status.json` ข้อมูลสำหรับหน้าเว็บ ดูหัวข้อด้านล่าง
- workflow จะ commit สองโฟลเดอร์นี้เมื่อมีการเปลี่ยนแปลง ประวัติ commit จึงเป็นหลักฐานเวลาอีกชั้นหนึ่ง
- ถ้าส่ง Discord ไม่สำเร็จ ระบบจะไม่บันทึก state รอบนั้น เพื่อให้รอบถัดไปส่งใหม่

ประเภทเหตุการณ์ใน log: `startup`, `source_added`, `new`, `update`, `resolved`, `info`, `aws`, `id_lookup`, `close_lookup`, `remark`, `remark_cleared`, `state_reset`
รายการ AWS ที่ไม่ได้แจ้งจะมี `notified: false` พร้อม `skip_reason` (`filtered`, `old`, `cap`) ส่วน incident ของ Claude ที่ update ล่าสุดเก่ากว่า 24 ชั่วโมงจะมี `skip_reason` เป็น `old`

## ข้อมูลสำหรับหน้าเว็บ (`state/status.json`)

ทุกรอบที่รันสำเร็จ ระบบจะเขียนสรุปสถานะล่าสุดไว้ในไฟล์เดียว เพื่อให้หน้าเว็บนำไปแสดงได้โดยไม่ต้องอ่าน state หรือ log เอง

| Field | ความหมาย |
|---|---|
| `schema` | เลขรูปแบบไฟล์ จะเพิ่มเมื่อเปลี่ยนจนหน้าเว็บเดิมอ่านไม่ได้ (การเพิ่ม field ใหม่ไม่เปลี่ยนเลขนี้) |
| `checked_at` | เวลาของรอบที่เขียนไฟล์ (UTC) |
| `providers[]` | `ms365`, `ms_consumer`, `azure`, `aws`, `claude` |
| `providers[].items[]` | เหตุที่ยังเปิดอยู่ มี `long_running: true` เมื่อต้นทางไม่ได้ update เกิน 7 วัน (`long_running_days`) |
| `providers[].sources[]` | เวลาที่อ่านแหล่งนั้นได้ครั้งล่าสุด (`checked_at`) และจำนวนนาทีที่ควรถือว่าข้อมูลเก่า (`stale_after_minutes`) |
| `history[]` | เหตุที่ปิดแล้วใน 7 วันล่าสุด ไม่เกิน 50 รายการ `first_seen_at` คือเวลาที่ระบบเห็นครั้งแรก ไม่ใช่เวลาที่เหตุเริ่ม |

- ถ้าอ่านแหล่งใดไม่ได้ ระบบจะคงข้อมูลและ `checked_at` เดิมของแหล่งนั้นไว้ **ผู้นำไปใช้ต้องตรวจ `checked_at` เอง** และไม่ควรแสดงข้อมูลเก่าเป็นสถานะปกติ
- `items` ว่างหมายถึงไม่พบเหตุที่ประกาศ ไม่ได้ยืนยันว่าบริการทำงานปกติ
- รายการ AWS ในไฟล์นี้มีทุก region และไม่ใช้ `AWS_ALERT_FILTER`
- feed ของ AWS ไม่มีช่องสถานะ ระบบจึงถือว่าประกาศของบริการและ region เดียวกันเป็นเหตุเดียวกัน และยังเปิดอยู่จนกว่าจะมีประกาศ `Service is operating normally` หรือ `[Resolved]` หรือ AWS ถอดเหตุนั้นออกจาก feed
- ถ้าสร้างไฟล์นี้ไม่สำเร็จ การเฝ้าและการแจ้งเตือนยังทำงานตามปกติ และมี warning ในแท็บ Actions
- ก่อนรุ่น 1.0 รูปแบบไฟล์อาจเปลี่ยนได้

## ทดสอบบนเครื่อง

```bash
# ใช้ข้อมูลจำลอง ไม่เรียกเว็บ ไม่ส่ง Discord ไม่บันทึกอะไร
python3 watch.py --dry-run --fixtures tests/fixtures --now 2026-11-13T09:00:00Z

# เรียกเว็บจริง แต่พิมพ์ผลแทนการส่ง Discord
python3 watch.py --dry-run
```

ในโฟลเดอร์ fixture ไฟล์ที่มีข้อความ `HTTP 403` จะจำลองการโดน block และถ้าลบไฟล์ใดออกจะจำลองการเชื่อมต่อไม่ได้

## ข้อจำกัด

- **ไม่ใช่มุมมองของ tenant คุณ** หน้าสถานะสาธารณะแสดงเฉพาะเหตุวงกว้าง ส่วนหน้า UPenn เป็นมุมมองของ tenant อื่นและคัดเฉพาะบริการที่เขาใช้ เหตุที่กระทบเฉพาะ tenant หรือภูมิภาคของคุณอาจไม่ขึ้นทั้งสองแหล่ง แหล่งที่ตรงที่สุดคือ Service health ใน admin center ของ tenant คุณเอง
- **อาจช้ากว่าความจริง** ทั้งจากฝั่ง vendor และจาก GitHub Actions ซึ่งไม่รับประกันว่ารอบตั้งเวลาจะตรงนาที
- **endpoint ของ Microsoft ไม่มีเอกสารทางการ** อาจเปลี่ยนหรือปิดได้ ถ้าเกิดขึ้นจะเห็นเป็น remark `shape`, `parse` หรือ `blocked`
- **หน้า UPenn เป็นเว็บบุคคลที่สาม** อาจเปลี่ยนรูปแบบหรือปิดได้ทุกเมื่อ ถ้าใช้ไม่ได้จะเห็น remark และข้อความจากหน้าสาธารณะยังส่งตามปกติ แต่ไม่มี incident ID และไม่มีข้อมูลปิดเหตุ
- **GitHub อาจปิด workflow ตั้งเวลา** ของ repo ที่ไม่มีความเคลื่อนไหวนาน ระบบนี้ commit `state.json` อย่างน้อยวันละครั้งจึงไม่ควรเข้าเงื่อนไข ถ้าการแจ้งเตือนเงียบผิดปกติให้ตรวจแท็บ Actions
- เป็นเครื่องมือช่วยรับรู้เหตุการณ์ ไม่ใช่แหล่งอ้างอิงทางการ ให้ยืนยันกับหน้าสถานะของ vendor ทุกครั้ง

## License

ซอร์สโค้ดใน repo นี้เผยแพร่ภายใต้ [MIT License](LICENSE)

MIT license ครอบคลุมเฉพาะซอร์สโค้ด ข้อความสถานะและประกาศที่บันทึกอยู่ใน `logs/` และ `state/` เป็นของผู้ให้บริการแต่ละราย (Microsoft, Amazon Web Services, Anthropic) และไม่อยู่ภายใต้ license นี้

โครงการนี้ไม่มีส่วนเกี่ยวข้องกับ และไม่ได้รับการรับรองจาก Microsoft, Amazon Web Services หรือ Anthropic
