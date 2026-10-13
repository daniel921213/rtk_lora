# YD-RP2040：Linux RTCM → 透傳 LoRa

這是 [YD-RP2040 透傳韌體](yd_rp2040_rtcm_rylr_sender.ino)。Linux 輸入經 RTCM3 解析與 CRC-24Q 驗證後，完整訊框的原始 bytes 直接寫入 LoRa UART。兩組 UART 都是 **115200、8N1**；USB 是獨立的日誌介面。

本版依你們已配置好的**透傳模式**運作：開機和發送時都不送 AT 指令、不加入位址／長度前綴或額外換行，也不等待 `+OK`。RTCM 自己的 `D3` 標頭與 CRC 完整保留。無線分包與配對由 LoRa 透傳韌體處理；程式每輪最多寫 32 bytes 是主迴圈的處理上限，不是無線封包大小。

原廠 [RYLR998 資料表](https://reyax.com/upload/products_download/download_file/RYLR998_EN.pdf) 提到可提供特殊透傳韌體。本程式假設組員已完成兩端的透傳配置；它不會將普通 AT 韌體自動切換成透傳，也不會設定模組位址或無線參數。

## 接線

先斷電再接線。以板上印的 **GP / GPIO 腳號** 為準；舊板的 PA10、PA2 等接法已不適用。

| 訊號來源 | 接到 |
| --- | --- |
| STM32MP157 Linux 的 UART TX（輸出 RTCM） | YD-RP2040 **GP17**（UART0 RX，圖中排針位置 22） |
| YD-RP2040 **GP16**（UART0 TX，圖中排針位置 21） | STM32MP157 Linux 的 UART RX |
| RYLR998 TXD | YD-RP2040 **GP5**（UART1 RX，圖中排針位置 7） |
| YD-RP2040 **GP4**（UART1 TX，圖中排針位置 6） | RYLR998 RXD |
| STM32MP157、YD-RP2040、RYLR998 的 GND | 全部共地 |
| YD-RP2040 的 USB | 電腦，用於燒錄及查看日誌 |
| RYLR998 VCC | 足以供應發射電流的 **3.3 V** 電源 |

GP16 已配置為 UART TX，目前韌體只接收 Linux 資料，沒有對 Linux RX 回傳文字或封包；日誌由板上 USB 輸出。GPIO 編號與排針位置不同，以上排針位置依你提供的板圖標示。Linux 的 TX 必須是 3.3 V UART 訊號；不要將 5 V 訊號接到 RP2040 GPIO 或 RYLR998。電腦接收端的 RYLR998／USB-TTL 是另一組設備，仍可照原本方式接電腦。

## Arduino IDE 燒錄

1. 用 Arduino IDE 開啟 `yd_rp2040_rtcm_rylr_sender.ino`。若尚未安裝 Arduino-Pico 核心，在「偏好設定 → 額外開發板管理員網址」加入 `https://github.com/earlephilhower/arduino-pico/releases/download/global/package_rp2040_index.json`，再從開發板管理員安裝 **Raspberry Pi Pico/RP2040/RP2350**（Earle F. Philhower）。
2. 選「工具 → 開發板 → Raspberry Pi Pico/RP2040/RP2350 → **VCC-GND YD RP2040**」。USB Stack 選 **Pico SDK**；Upload Method 選 **Default (UF2)**。Flash Size 可先用預設的 **2MB (no FS)**，若確知板上快閃記憶體容量再選相應設定。
3. 第一次燒錄：按住板上的 **BOOT / BOOTSEL**，插上 USB 或在按住時按一下 RESET，待電腦出現 `RPI-RP2` 磁碟後放開。Arduino IDE 的 Port 選 **UF2 Board**（若有顯示），按「上傳」。也可以直接把本資料夾的 [`yd_rp2040_rtcm_rylr_sender.ino.uf2`](yd_rp2040_rtcm_rylr_sender.ino.uf2) 複製到 `RPI-RP2` 磁碟。燒錄後磁碟消失、板子重新執行程式是正常現象。
4. 之後若 USB 串列埠已正常出現，通常可選該 COM 埠直接上傳；若無法自動進入燒錄模式，再重做第 3 步。

**不要選** STM32F401RCTx、STM32CubeProgrammer、DFU 或原本的 COM 串口燒錄方式。這份 sketch 不需要 Black Pill 版的 `build_opt.h`。

附上的 UF2 以 Arduino-Pico **6.3.0**、`VCC-GND YD RP2040`、預設 **2MB (no FS)** 設定編譯。若日後修改 `.ino`，請重新編譯產生新的 UF2，避免燒入舊版本。

## 看 YD-RP2040 收到什麼

燒錄完成後，Windows 裝置管理員會看到 **YD-RP2040 板上 USB 的 COM 埠**。Arduino IDE 的序列監控視窗選該埠、115200 baud；或在 PowerShell 執行：

```powershell
python -m serial.tools.miniterm COM7 115200
```

將 `COM7` 換成實際埠號；按 **Ctrl+]** 離開 miniterm。打開監控視窗後會看到 `RP monitor attached mode=TRANSPARENT LinuxRX=GP17 LinuxTX=GP16 LoRaRX=GP5 LoRaTX=GP4 baud=115200`，接著每秒有一行 `RP stat ...`。USB 日誌與 Linux RTCM 接收使用不同介面，監控時 Linux TX 仍維持接在 GP17。

接收端 LoRa／USB-TTL 的 COM 埠，在 repository 根目錄執行：

```powershell
python lora/rylr/monitor_pc.py --port COM5 --transparent --diagnose
```

若目前終端機已在 `lora/rylr` 資料夾，則執行：

```powershell
python .\monitor_pc.py --port COM5 --transparent --diagnose
```

COM5 要依接收端實際埠號調整。這個視窗直接解析原始 RTCM，不依賴 `+RCV` 包裝，會印出 `[RTCM ...] type=... bytes=... CRC=OK`，含觀測資料的 MSM 也會顯示衛星／訊號／觀測數。透傳串流不提供 AT 接收包裝中的來源位址、RSSI、SNR 或無線封包邊界，因此此模式不顯示這些欄位。Ctrl+C 可停止監控。

| 欄位 | 意義 |
| --- | --- |
| `rxB` | 這一秒 GP17 收到的位元組數；`0` 表示沒有收到 Linux 資料 |
| `ok` / `bad` / `noise` | 這一秒 CRC 正確訊框／CRC 錯誤訊框／丟棄的非訊框資料 |
| `raw` | 這一秒收到的前 12 個原始位元組，RTCM3 通常以 `D3` 開頭 |
| `part` / `ov` | 半包逾時次數／解析緩衝區溢位累計次數 |
| `q` / `drop` | 待發送 RTCM 訊框數／佇列滿時丟棄的累計訊框數 |
| `sent` | 已完整寫入 LoRa UART 的 RTCM 訊框累計數 |
| `txB` | 已寫入 LoRa UART 的位元組累計數 |
| `mode=TRANSPARENT` | 程式採用透傳輸出；不是模組連線或遠端收件確認 |

例如 `RP frame CRC=OK type=1005 ...` 代表收到並驗證一個 RTCM 訊框；`RP forward bytes=25 sent=... txB=...` 代表該訊框已完整交給 UART。`ok` 大於 0 且 `sent`、`txB` 持續增加，表示解析與 UART 輸出有運作。遠端是否收到，要看電腦接收端的 `monitor_pc.py --transparent` 顯示 `CRC=OK`。

透傳版沒有 AT 回覆或 `radio=READY`／`FAULT` 判定。普通板載 LED（核心設定為 GP25）在完整訊框寫入 UART 時短亮；若實際板子使用不同 LED 配置，仍以 USB 日誌判斷。若 LoRa TXD 有輸入，`RP lora rxB=... text="..."` 會以文字顯示前 48 bytes（`\r`、`\n` 為換行，其他不可列印字元以 `\xHH` 表示），這些資料不會當作發送確認。

## 開機暫停轉送

RYLR 透傳韌體上電後約 10 秒是 AT 視窗。LoRa 與 YD-RP2040 同時上電時，韌體開機後前 **12 秒**只收 RTCM 進佇列、不寫給 LoRa（佇列滿時丟最舊的），之後日誌顯示 `RP lora boot hold over; forwarding RTCM` 才開始轉送。USB 測試輸入不受此限制，可在這段時間送 AT 指令。

## 開機檢查 LoRa 有沒有電、線有沒有接對

插上 Type-C 後前 9 秒，韌體每 0.5 秒對 LoRa 送 `AT`（LoRa 須接 TXD → GP5）。LoRa 有 3.3 V 電、GP4 → RXD 與 TXD → GP5 都接對，才會在它的 AT 視窗內回 `+OK`。結果顯示在每秒 `RP stat` 行末的 `lora_check=`：`OK` 代表通過，`NO_REPLY` 代表 9 秒內沒回應，`running` 代表還在檢查。只有 RP2040 與 LoRa 一起上電時才準確；只按 RP2040 的 RESET 時 LoRa 不會重開，會顯示 `NO_REPLY`。

## 測試發射端 LoRa 有沒有發射

在 YD-RP2040 的 USB 監控視窗輸入一行文字並按 Enter（Arduino IDE 的換行設定選 **NL** 或 **Both NL & CR**），韌體會在兩個 RTCM 訊框之間把該行 + `\r\n` 寫給 LoRa，日誌顯示 `RP usb->lora text="..."` 與 `RP usb->lora done bytes=...`。一次只貼一行：Arduino IDE 會把貼上的多行併成以空格分隔的一行，模組無法辨識。此功能只在手動輸入時動作，不影響 RTCM 轉送與 `sent`。

| 輸入 | 結果 | 代表什麼 |
| --- | --- | --- |
| `AT` | `RP lora ... text="+OK\r\n"` | 發射端模組在 AT 模式（開機 10 秒內的 AT 視窗，或沒有進入透傳） |
| `hello` | 接收端 `monitor_pc.py --diagnose` 出現 `[serial] bytes/s=7 first=68 65 6c 6c 6f 0d 0a` | 發射端有發射、無線鏈路與接收端都正常 |
| 任何輸入 | 兩邊都沒有反應 | 發射端模組沒收到 GP4 資料或沒有發射：查 GP4 → LoRa RXD、3.3 V 供電、模組是否完成透傳設定 |

Linux 端既有的 `rtk_base/stm_forward.py` 可繼續輸出原始 RTCM 到同一條 UART TX，輸出鮑率維持 115200。新版 `stm_forward.py --diagnose` 可同時顯示 GNSS 輸入與 UART 輸出的 bytes，操作與欄位說明見 [基站 README](../../rtk_base/README.md)。需先同步新版腳本到 Linux；檢查前停止原本的轉送程序，避免同時開兩份讀取同一個 GNSS 串口。Linux `outB` 有增加而 RP2040 `rxB=0` 時，檢查 Linux 輸出埠是否對應接線的 TX、TX → GP17、共地與鮑率。

兩端 LoRa 的 UART 鮑率與無線配置需由組員設好。如果透傳韌體需要發送間隔或流量限制，需依該韌體文件調整；本版沒有無線忙碌回覆或硬體流控，UART 寫入成功不能證明模組完成無線發射。`drop` 只統計本程式的佇列丟棄，遠端 CRC 正確也不代表所有訊框都收到。

腳位及 USB UART 用法依據 [Arduino-Pico Serial Ports 文件](https://arduino-pico.readthedocs.io/en/latest/serial.html) 與已安裝核心的 `vccgnd_yd_rp2040` 板型定義；BOOTSEL/UF2 流程依據 [Arduino-Pico 安裝文件](https://arduino-pico.readthedocs.io/en/latest/install.html)。
