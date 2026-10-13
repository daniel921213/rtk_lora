# 2026-10-01 LoRa RTCM 成功測試紀錄

以下逐行保存使用者先前在對話中貼出的**成功片段**。原始連續監控檔未存於本 repository，因此這不是整場測試的完整逐秒日誌；未貼出的封包、起訖時間和漏包率無法還原。`16:51` 是 Black Pill 日誌顯示的時間；電腦端六筆封包未附時間戳。

## 1. Black Pill 燒錄成功

```text
Sketch uses 17520 bytes (6%) of program storage space. Maximum is 262144 bytes.
Global variables use 18212 bytes (27%) of dynamic memory, leaving 47324 bytes for local variables. Maximum is 65536 bytes.
Selected interface: serial
STM32CubeProgrammer v2.23.0
Serial Port COM6 is successfully opened.
Port configuration: parity = even, baudrate = 115200, data-bit = 8, stop-bit = 1.0, flow-control = off
Activating device: OK
Board       : --
Chip ID: 0x423
BootLoader protocol version: 3.1
Device name : STM32F401xB/C
NVM size    : 256 KBytes (default)
Warning: Available NVM size can be less than displayed value depending on part number
Device type : MCU
Revision ID : --
Device CPU  : Cortex-M4
Opening and parsing file: blackpill_rtcm_rylr_sender.ino.bin
Memory Programming ...
  File          : blackpill_rtcm_rylr_sender.ino.bin
  Size          : 17.55 KB
  Address       : 0x08000000
Erasing memory corresponding to segment 0:
Erasing internal memory sectors [0 1]
Download in Progress:
File download complete
Time elapsed during download operation: 00:00:03.249
RUNNING Program ...
  Address:      : 0x8000000
Start operation achieved successfully
```

燒錄埠 `COM6` 是當時的序列燒錄埠；Windows COM 號可能隨設備和接線變動。

## 2. Black Pill 收到、驗證並交給發射端 LoRa

```text
16:51:50.645 -> BP frame CRC=OK type=1084 bytes=28 head=D3 00 16 43 CD 07 05 9E 2C 12 00 40
16:51:50.645 -> BP frame CRC=OK type=1094 bytes=28 head=D3 00 16 44 6D 07 03 0C 17 52 00 40
16:51:50.645 -> BP radio rx=+OK state=WAIT_SEND
16:51:50.645 -> BP send to=67 bytes=28 offset=0
16:51:50.679 -> BP radio rx=+OK state=WAIT_SEND
16:51:50.679 -> BP send to=67 bytes=28 offset=0
16:51:50.712 -> BP radio rx=+OK state=WAIT_SEND
16:51:50.712 -> BP send to=67 bytes=28 offset=0
16:51:50.712 -> BP radio rx=+OK state=WAIT_SEND
16:51:50.745 -> BP send to=67 bytes=28 offset=0
16:51:50.745 -> BP radio rx=+OK state=WAIT_SEND
16:51:50.779 -> BP send to=67 bytes=28 offset=0
16:51:50.779 -> BP stat rxB=165 ok=6 bad=0 noise=0 part=0 ov=0 q=0 drop=0 sent=761 radio=WAIT_SEND fault=- raw=D3 00 13 3E DD 07 03 B8 F5 78 05 D0 skipped=0
16:51:50.779 -> BP radio rx=+OK state=WAIT_SEND
16:51:51.633 -> BP frame CRC=OK type=1005 bytes=25 head=D3 00 13 3E DD 07 03 B8 F5 78 05 D0
16:51:51.633 -> BP send to=67 bytes=25 offset=0
16:51:51.633 -> BP frame CRC=OK type=1074 bytes=28 head=D3 00 16 43 2D 07 03 0C 26 F2 00 40
16:51:51.633 -> BP frame CRC=OK type=1084 bytes=28 head=D3 00 16 43 CD 07 05 9E 3B B2 00 40
16:51:51.633 -> BP frame CRC=OK type=1094 bytes=28 head=D3 00 16 44 6D 07 03 0C 26 F2 00 40
16:51:51.665 -> BP radio rx=+OK state=WAIT_SEND
16:51:51.665 -> BP send to=67 bytes=28 offset=0
16:51:51.666 -> BP radio rx=+OK state=WAIT_SEND
16:51:51.666 -> BP send to=67 bytes=28 offset=0
16:51:51.698 -> BP radio rx=+OK state=WAIT_SEND
16:51:51.698 -> BP send to=67 bytes=28 offset=0
16:51:51.737 -> BP radio rx=+OK state=WAIT_SEND
16:51:51.737 -> BP send to=67 bytes=28 offset=0
16:51:51.765 -> BP radio rx=+OK state=WAIT_SEND
16:51:51.765 -> BP stat rxB=165 ok=6 bad=0 noise=0 part=0 ov=0 q=1 drop=0 sent=767 radio=READY fault=- raw=D3 00 13 3E DD 07 03 B8 F5 78 05 D0 skipped=0
16:51:51.765 -> BP send to=67 bytes=28 offset=0
16:51:51.765 -> BP radio rx=+OK state=WAIT_SEND
16:51:52.611 -> BP frame CRC=OK type=1005 bytes=25 head=D3 00 13 3E DD 07 03 B8 F5 78 05 D0
16:51:52.642 -> BP send to=67 bytes=25 offset=0
```

這段的 `rxB=165 ok=6 bad=0 noise=0 drop=0` 表示該秒收到 165 個位元組並解出 6 個有效 RTCM 框架；`sent=761` 到 `767` 是發射端模組已接受的累計送出數。`+OK` 本身只證明發射端接受命令，接收端證據見下一節。

## 3. 電腦端六筆完整接收紀錄

```text
[packet 361] bytes=25 RSSI=-6 SNR=8 hex=d3 00 13 3e dd 07 03 b8 f5 78 05 d0 8b 79 68 e8 80 06 3f 64 0e 00 a3 92 68
  [RTCM 361] type=1005 bytes=25 CRC=OK
[packet 362] bytes=28 RSSI=-6 SNR=10 hex=d3 00 16 43 2d 07 03 24 71 b2 00 40 00 00 00 00 00 00 00 00 00 00 00 00 00 75 59 ac
  [RTCM 362] type=1074 bytes=28 CRC=OK
[packet 363] bytes=28 RSSI=-6 SNR=10 hex=d3 00 16 43 cd 07 05 b6 86 72 00 40 00 00 00 00 00 00 00 00 00 00 00 00 00 e3 b6 88
  [RTCM 363] type=1084 bytes=28 CRC=OK
[packet 364] bytes=28 RSSI=-6 SNR=9 hex=d3 00 16 44 6d 07 03 24 71 b2 00 40 00 00 00 00 00 00 00 00 00 00 00 00 00 e9 2e 42
  [RTCM 364] type=1094 bytes=28 CRC=OK
[packet 365] bytes=28 RSSI=-6 SNR=10 hex=d3 00 16 46 4d 07 03 23 96 f2 00 40 00 00 00 00 00 00 00 00 00 00 00 00 00 a6 de 07
  [RTCM 365] type=1124 bytes=28 CRC=OK
[packet 366] bytes=28 RSSI=-5 SNR=10 hex=d3 00 16 45 ad 07 03 24 71 b0 00 40 00 00 00 00 00 00 00 00 00 00 00 00 00 88 b3 ac
  [RTCM 366] type=1114 bytes=28 CRC=OK
```

六筆皆來自使用者貼出的 `monitor_pc.py` 原始輸出，RTCM CRC 全部為 `OK`。五筆 28-byte MSM 訊息（1074、1084、1094、1124、1114）依其完整 hex 解析為 `sats=0, sigs=0, obs=0`，因此這次可確認無線傳輸與封包完整性，**不能據此確認基站有衛星觀測或 rover 達成 RTK FIX**。

## 4. 為什麼能說「傳輸成功」

資料要依序經過以下三關；上面的原始紀錄各有證據：

1. **程式確實寫進 Black Pill 並啟動**：燒錄訊息有 `Activating device: OK`、`File download complete`、`Start operation achieved successfully`。
2. **Black Pill 確實讀到並解出基站資料**：`rxB=165`、`ok=6`、`bad=0`，而 `BP frame CRC=OK` 表示收到的 RTCM 框架通過 CRC-24Q。`BP send to=67` 與發射端模組回的 `+OK` 表示它接受了發送命令。
3. **另一端真的收到**：電腦接收端印出六筆 `[packet]`，而每筆都有 `[RTCM] ... CRC=OK`。這比只看發射端的 `+OK` 更有力，因為 `+OK` 不是遠端收妥回條。

這些證據只涵蓋貼出的時間與六筆接收封包。沒有無線序號或完整連續日誌，不能推算整場測試的漏包率；`CRC=OK` 也不代表 RTCM **內容**足以完成 RTK 定位。

## 5. 燒錄畫面的數字與英文

| 原文 | 意思 |
| --- | --- |
| `Sketch uses 17520 bytes (6%)` | 編譯後程式占用約 17,520 位元組 Flash，約為顯示上限 262,144 位元組的 6%。 |
| `Global variables use 18212 bytes (27%)` | 全域／靜態變數占用 18,212 位元組 RAM；顯示還有 47,324 位元組供堆疊及其他執行期使用。這是**編譯時估計**，不是實際剩餘堆疊量。 |
| `Selected interface: serial` | 此次透過 **UART 序列埠燒錄**，不是 USB DFU。 |
| `COM6` | 當時 Windows 給燒錄用序列裝置的埠號；不等於固定的 LoRa 接收埠，重插後也可能變動。 |
| `parity = even, baudrate = 115200, data-bit = 8, stop-bit = 1.0` | 燒錄器連 STM32 內建 bootloader 時採用 115200、8 位資料、偶同位檢查、1 位停止位，即 **8E1**。正常執行此韌體的 UART 則是 **115200、8N1**。 |
| `Activating device: OK` | 燒錄器和 STM32 的 bootloader 成功建立通訊。 |
| `Chip ID: 0x423`、`STM32F401xB/C` | 燒錄器辨識的晶片識別碼與系列；`0x` 表示十六進位。 |
| `BootLoader protocol version: 3.1` | 晶片內建燒錄通訊協定版本，**不是**你寫的韌體版本。 |
| `NVM size: 256 KBytes` | 工具回報的非揮發性記憶體（Flash）容量；訊息本身也提醒實際容量依料號可能不同。 |
| `Board: --`、`Revision ID: --` | 工具沒有顯示板名／晶片修訂資訊；在這份紀錄中沒有阻止燒錄成功。 |
| `Device CPU: Cortex-M4` | 晶片的處理器核心類型。 |
| `Size: 17.55 KB` | 實際要寫入的 `.bin` 檔大小，與上方程式占用量接近；顯示方式和單位換算可能造成小差異。 |
| `Address: 0x08000000`、`RUNNING Program Address: 0x8000000` | STM32 Flash 中韌體開始的位置；兩種寫法是同一個十六進位地址，後者省略前導零。 |
| `Erasing internal memory sectors [0 1]` | 燒錄前抹除這次要寫入的 Flash 區段；不表示整片晶片所有區段都被抹除。 |
| `File download complete`、`Start operation achieved successfully` | 檔案寫入完成，工具成功要求晶片從該地址執行。 |

## 6. Black Pill 日誌每個欄位

用這行當例子：

```text
16:51:51.765 -> BP stat rxB=165 ok=6 bad=0 noise=0 part=0 ov=0 q=1 drop=0 sent=767 radio=READY fault=- raw=D3 00 13 3E DD 07 03 B8 F5 78 05 D0 skipped=0
```

`16:51:51.765` 是**電腦序列監控器顯示這一行的時間**，不是 GNSS 測量時間；`BP` 是 Black Pill；`stat` 是約每秒一次的狀態摘要。

| 欄位 | 英文／數字意思 | 這一行如何讀 |
| --- | --- | --- |
| `rxB` | Received bytes，從 Linux UART 收到的位元組數，**每次報告區間**計數 | `165`：這一秒左右收到 165 bytes。 |
| `ok` | 通過 CRC 的完整 RTCM 框架，**每次報告區間**計數 | `6`：這一秒左右解出六筆有效框架。 |
| `bad` | CRC 錯誤的 RTCM 框架，**每次報告區間**計數 | `0`：這段沒有檢出壞 CRC。 |
| `noise` | RTCM 解析器為了重新同步而丟棄的**輸入位元組**，**每次報告區間**計數 | `0`：這段沒有丟棄輸入位元組。這不是無線電的 RF 雜訊數值；若 Linux 混入 NMEA，也可能增加。 |
| `part` | Partial frame timeout，RTCM 半截訊息等太久被清除的次數，**每次報告區間**計數 | `0`：這段沒有逾時清除。 |
| `ov` | 解析緩衝區 overflow，**開機後累計**次數 | `0`：目前沒有緩衝區溢位。 |
| `q` | Queue，尚在佇列等待發送的**完整 RTCM 框架數**；當下快照，不含正在傳的 active frame | `1`：當時有一筆等候；短暫 `1` 不等於遺失。 |
| `drop` | 佇列滿時被捨棄的舊 RTCM 框架，**開機後累計**數 | `0`：尚未因佇列滿而丟框架。 |
| `sent` | 發射端 RYLR998 回覆 `+OK` 後計入的 **AT+SEND 資料塊**，**開機後累計**數 | `767`；前一筆狀態是 `761`，期間增加六塊。較大的 RTCM 可能拆成數塊，所以它不一定等於 RTCM 框架數。 |
| `radio` | Black Pill 對發射端 RYLR998 的 AT 通訊狀態 | `READY`：可發下一塊；`WAIT_SEND`：已送命令，正在等本地模組 `+OK`；`FAULT`：AT 通訊故障。 |
| `fault` | 最近一次 AT 故障原因 | `-`：沒有記錄到故障。 |
| `raw` | 該次報告區間收到的**前 12 個 Linux UART 位元組**，以十六進位顯示 | `D3` 是 RTCM3 開頭；這不是整筆框架。`raw=-` 代表該段沒有輸入樣本。 |
| `skipped` | 除錯輸出佇列塞滿而略過的日誌行數，**開機後累計** | `0`：沒有略過。 |

另外三種常見行：

| 日誌 | 意思 |
| --- | --- |
| `BP frame CRC=OK type=1084 bytes=28 head=...` | Black Pill 從 Linux 輸入解出一筆 28-byte RTCM 框架，CRC 正確；`head` 只顯示其**前 12 bytes**。韌體每次報告最多印四行 `BP frame`，所以 `ok=6` 卻看見少於六行並不矛盾。 |
| `BP send to=67 bytes=28 offset=0` | 準備用 `AT+SEND` 把 28 bytes 從偏移 0 送往**目的地址 67**。若框架大於單塊上限，後續塊的 `offset` 會增加。 |
| `BP radio rx=+OK state=WAIT_SEND` | **本地發射端 RYLR998** 接受前一條 AT 發送命令；它不是遠端接收確認。`rx` 在此指 Black Pill 收到模組的 AT 回覆。 |

RYLR998 的 `AT+SEND`、`+OK` 和 `+RCV` 格式見 [REYAX 官方 AT 指令文件](https://reyax.com/upload/products_download/download_file/LoRa_AT_Command_RYLR998_RYLR498_EN.pdf)。

## 7. 電腦端 `[packet]` 與 `[RTCM]` 每個欄位

用第 362 筆當例子：

```text
[packet 362] bytes=28 RSSI=-6 SNR=10 hex=d3 00 16 43 2d ... 75 59 ac
  [RTCM 362] type=1074 bytes=28 CRC=OK
```

| 欄位 | 意思 |
| --- | --- |
| `packet 362` | `monitor_pc.py` 這次啟動後**第 362 筆符合來源地址 69 的 `+RCV`**。這是電腦程式自己的計數，**不是無線封包序號**，不能因為看見 361～366 就推論空中沒有漏包。 |
| `bytes=28` | 接收端 LoRa 交給電腦的資料長度是 28 bytes；這筆恰好也是一個完整 RTCM 框架。 |
| `RSSI=-6` | Received Signal Strength Indicator，接收端 RYLR998 回報的訊號強度；其文件例子以 dBm 表示。這是接收當下的模組讀值，不能直接換算成測試距離。 |
| `SNR=10` | Signal-to-Noise Ratio，接收端 RYLR998 回報的訊號相對雜訊的數值；一般愈高愈有餘裕，但不能單靠它證明沒有漏包。 |
| `hex=d3 00 16 ...` | 無線**資料內容**逐位元組用十六進位印出來。這筆 28 bytes 小於監看器預設的 32-byte 顯示上限，所以原始紀錄中的 hex 是完整內容。 |
| `RTCM 362` | 監看程式這次啟動後第 362 筆通過 CRC 的完整 RTCM 框架；它是**另一個本地計數器**。這次兩個編號剛好相同，不能假設永遠一樣。 |
| `type=1074` | RTCM 訊息類型編號；1074 是 GPS 的 MSM4 觀測訊息類型。 |
| `CRC=OK` | 程式重新計算 CRC-24Q，與框架尾端三個 CRC 位元組相符。可證明**這一筆收到的資料未在傳輸中被檢出的錯誤破壞**，不能證明所有未收到的封包都存在。 |

`RTCM3` 框架以 `D3` 開頭，接下來兩個位元組包含資料長度，最後三個位元組是 CRC。例如 `D3 00 16` 中的 `00 16` 是十六進位 `0x16` = 十進位 **22 bytes 資料**；加上前方 3-byte 框架頭和後方 3-byte CRC，總長 **28 bytes**。`D3 00 13` 則是 `0x13` = 19 bytes 資料，總長 **25 bytes**。每個 `00` 或 `D3` 都是一個 byte，不是一般可閱讀的文字。

| `type` | 內容種類 |
| ---: | --- |
| `1005` | 基站天線參考點座標（ARP）訊息；出現此類型不保證座標設定本身正確。 |
| `1074` | GPS MSM4 觀測訊息。 |
| `1084` | GLONASS MSM4 觀測訊息。 |
| `1094` | Galileo MSM4 觀測訊息。 |
| `1114` | QZSS MSM4 觀測訊息。 |
| `1124` | BeiDou MSM4 觀測訊息。 |

MSM 是 Multiple Signal Message，`4` 是其子類型。這五筆 MSM 雖然 CRC 正確，但從完整內容解析後均為 `sats=0`（衛星數）、`sigs=0`（訊號種類數）、`obs=0`（觀測資料格數），因此**是空的觀測訊息**。這就是「傳輸成功」與「基站已有可用 RTK 觀測資料」的差別。[RTKLIB 原始碼](https://github.com/tomojitakasu/RTKLIB/blob/master/src/rtcm3.c)可作為 RTCM 1005 與 MSM 解碼的參考。

若使用目前版本 `monitor_pc.py` 重新測試，還會每五秒看到 `[summary]`：`packets` 是符合地址 69 的接收塊累計數，`CRC_OK` 是通過 CRC 的 RTCM 框架累計數，`CRC_BAD` 是已收到但 CRC 不符的框架累計數，`malformed_radio` 是模組 `+RCV` 格式不完整或逾時的累計次數，`MSM_with_obs` 是含觀測資料的 MSM 框架數，`MSM_empty` 是沒有觀測資料的 MSM 框架數。加上 `--diagnose` 時，`[serial] bytes/s` 是電腦序列埠每秒實際讀到的**所有**位元組數，`first` 是其中前 32 bytes；它們也可能是 AT 文字或接錯線時的 Black Pill 除錯文字。
