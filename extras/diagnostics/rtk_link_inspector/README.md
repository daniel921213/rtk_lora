# RTK 鏈路診斷（rtk_link_inspector）

同時接上基站 RTK-1612、基站 RP2040、ROVER 端 LoRa、ROVER RTK-DUAL，把每一個位元組都存下來，並回答一個問題：**為什麼 RTK-DUAL 還沒 FIX、到底卡在哪一段**。

只需要 Python 3.10 以上和 `pyserial`（repo 的 `requirements.txt` 已有），GUI 用內建的 Tkinter。

```
python extras\diagnostics\rtk_link_inspector\rtk_link_inspector.py              # 接實機
python extras\diagnostics\rtk_link_inspector\rtk_link_inspector.py --simulate   # 沒有硬體，先看畫面
python extras\diagnostics\rtk_link_inspector\rtk_link_inspector.py --replay <紀錄資料夾>            # 重播
python extras\diagnostics\rtk_link_inspector\rtk_link_inspector.py --replay <資料夾> --no-gui      # 只印分析總結
python -m unittest discover -s extras\diagnostics\rtk_link_inspector\tests                         # 測試
```

## 四個埠要接什麼

| GUI 角色 | 接哪裡 | 設定 |
|---|---|---|
| 基站 RTK-1612 | RTK-1612 板子自己的 micro-USB | 115200，DTR/RTS 不勾 |
| 基站 RP2040 日誌 | YD-RP2040 的 USB | **DTR 要勾**（韌體只在 DTR=True 時輸出日誌）；程式永遠不寫這個埠 |
| ROVER LoRa 接收 | ROVER 端 RYLR998 的 CP2102 USB | 115200，**DTR 不能勾**（DTR 會讓 RYLR998 卡在 reset） |
| ROVER RTK-DUAL | RTK-DUAL 的 UART0（USB-UART） | 115200（RTK-DUAL-C 版是 460800） |

基站 RTK 的 micro-USB 和 RP2040 讀的是同一條 UART0 TX，所以「基站 RTK-1612」埠看到的就是基站送出的完整 RTCM。RP2040 的 USB 只有統計和每個訊框的前 12 bytes。

### 「RTCM 給 RTK-DUAL」要選哪個

- **LoRa 接收埠 → 寫進 RTK-DUAL**：LoRa dongle 接筆電，由程式把收到的 RTCM 寫進 RTK-DUAL，和 Jetson 上的 lora_bridge 一樣。預設只寫 CRC 正確的完整訊框。
- **基站 RTK 直連 → 寫進 RTK-DUAL（繞過 LoRa）**：對照組，用來判斷問題在 LoRa 還是在基站。
- **不轉發**：LoRa 模組用線直接接在 RTK-DUAL 的 UART1 上時選這個。

## 建議的測試順序（每段都可以在下方「加註記」）

1. 全部接好，選「LoRa 接收埠 → 寫進 RTK-DUAL」，靜止在空曠處 10 分鐘。
2. 改選「基站 RTK 直連 → 寫進 RTK-DUAL」5 分鐘。
   - 這段很快 FIX、但 LoRa 那段不行 → 問題在 LoRa 鏈路。
   - 兩段都不 FIX → 問題在基站資料：天線、天線增益或供電、座標、衛星數。
3. 回到 LoRa，車上 GS LoRa 開一段、拔掉一段，各 5 分鐘，並加註記。
4. 把基站搬遠，看送達率和缺的 epoch 從什麼距離開始變多。

### 基站和 ROVER 接不到同一台筆電時

兩台筆電各開一個程式：基站那台只接兩個基站埠，ROVER 那台只接 LoRa 和 RTK-DUAL。兩台的 Windows 時間要先同步。回來後把兩個資料夾一起重播，就會合併成同一份分析：

```
python rtk_link_inspector.py --replay <基站資料夾> <ROVER資料夾>
```

## 每一頁看什麼

- **診斷總覽**：最上面的紅、橘、綠橫幅是「最可能卡住 FIX 的地方」。中間是逐項檢查，下方是 10 分鐘時間軸，依序是定位狀態、epoch 是否完整、每秒位元組數、共同雙頻衛星數。
- **RTCM 封包**：上半部是每種訊息的數量、大小、頻率、送達率和延遲，下半部是每一個訊框。點一列可以看完整解碼（每顆衛星每個訊號的 CNR、lock time、半周、偽距）和 hex。
  - 「遺失」的定義：基站送出後 8 秒內，LoRa 沒有收到 bytes 一模一樣的訊框。
- **Epoch 比對**：每一秒基站送了哪些訊息、LoRa 收到哪些、缺了什麼。缺 1074 代表那一秒 GPS 不能做 RTK，缺 1005 代表沒有基站座標。
- **衛星**：
  - ROVER 欄位來自 GSV 和 GSA，基站欄位來自 MSM。
  - 橘色列是 ROVER 看得到（仰角 ≥ 20°）但基站沒有的衛星，代表基站那個方位被擋。
  - 綠色列是雙頻都共同的衛星。
- **原始資料**：每個埠的 NMEA、文字和 RTCM，一行一則。無法辨識的 bytes 會用 hex 顯示。
- **RP2040 / LoRa**：
  - RP2040 每秒的 stat，例如 drop 不是 0，代表佇列滿了、LoRa 送不完。
  - ROVER 這顆 RYLR998 讀到的設定，會和團隊的 RTCM LoRa 設定比對：BAND 922000000、PARAMETER 5,9,1,12、CRFOP 22、NETWORKID 18、ADDRESS 0、MODE 0、IPR 115200、VER RYLR998_REYAX_V1.3.0T。
- **查詢指令**：只放 datasheet 裡的查詢指令（VER、FIXRATE?、GETBASEXYZ、ANTDIST? 等），checksum 自動計算。
- **Datasheet 重點**：從三份 datasheet 整理出和 FIX 有關的規格。最重要的一點是 LS-125-A 的 LNA 增益 40 dB，超過 RTK-1612 規定的 16–35 dB 和 RTK-DUAL 規定的 15–27 dB。

## 程式會寫什麼出去（安全性）

- 選了轉發，才會把 RTCM 寫進 RTK-DUAL。
- 按「查詢指令」頁的按鈕才會送指令。自訂指令如果不是查詢，會先跳出確認。
- RP2040 的埠永遠不寫，因為寫進去的字會被送上 LoRa。
- LoRa 會在兩種情況下重置並讀設定：勾了「LoRa 連線時重置並唯讀查詢設定」，或按了「現在重置並讀 LoRa 設定」。流程和 Jetson 的 lora_init 相同：
  - DTR 拉低 100 ms 讓 RYLR998 重開。
  - 在 10 秒的 AT 視窗內只送查詢（AT+BAND? 等）。
  - 8.5 秒之後絕不再寫，所以 AT 文字不會被當成資料發上空中。
  - 模組重開後大約 11 秒才開始收資料。

## 紀錄資料夾（`logs\YYYYMMDD_HHMMSS\`）

| 檔案 | 內容 |
|---|---|
| `raw_<埠>.bin` + `.idx.csv` | 每個埠收到的原始 bytes 和接收時間，可用 `--replay` 重播 |
| `rtcm_<埠>.rtcm3` | CRC 正確的 RTCM，可直接給 RTKLIB |
| `frames.csv` | 每個 RTCM 訊框：類型、大小、站號、GPST、衛星數、完整 hex |
| `delivery.csv` | 每個基站訊框有沒有被 LoRa 收到，以及延遲 |
| `epochs.csv` / `epoch_delivery.csv` | 每個 epoch 的內容，以及基站和 LoRa 逐 epoch 的比對 |
| `obs_<埠>.csv` | 每個 epoch、每顆衛星、每個訊號的 CNR、lock time、半周、相位有效、slip |
| `rover_status.csv` / `rover_sats.csv` | RTK-DUAL 的每筆 GGA 和 PLSHD；每顆衛星的仰角、方位、C/N0 |
| `lines_<埠>.txt` | NMEA、RP2040 日誌、AT 回覆、送出的指令 |
| `diagnosis.csv` | 每秒的診斷摘要 |
| `events.log` | 連線、FIX 變化、註記 |
| `summary.txt` | 關閉程式時寫入的總結 |
