# YD-RP2040：RTK RTCM → 透傳 LoRa

這是 [YD-RP2040 透傳韌體](yd_rp2040_rtcm_rylr_sender.ino)，用來取代基站原本的 STM32MP157。RTK 從 UART 送出的資料，經 RTCM3 解析與 CRC-24Q 驗證後，完整訊框的原始 bytes 直接寫入 LoRa UART；不是 RTCM 的資料（例如 NMEA）不會送上無線。RTK 與 LoRa 的 UART 都是 **115200、8N1**（程式開頭的 `RTK_BAUD`、`LORA_BAUD` 可分開調整）；USB 是獨立的日誌介面。

本版依你們已配置好的**透傳模式**運作：轉發時不送 AT 指令、不加入位址／長度前綴或額外換行，也不等待 `+OK`。RTCM 自己的 `D3` 標頭與 CRC 完整保留。無線分包與配對由 LoRa 透傳韌體處理；程式每輪最多寫 32 bytes 是主迴圈的處理上限，不是無線封包大小。

原廠 [RYLR998 資料表](https://reyax.com/upload/products_download/download_file/RYLR998_EN.pdf) 提到可提供特殊透傳韌體。本程式假設組員已完成兩端的透傳配置；它不會將普通 AT 韌體自動切換成透傳，也不會設定模組位址或無線參數。RTK 的基站設定也要事先存在 RTK 裡，上電就自動輸出 RTCM；本韌體不會對 RTK 送任何指令。

## 接線

先斷電再接線。以板上印的 **GP / GPIO 腳號** 為準；排針位置依板圖標示（左側 1～20、右側 21～40）。

| 訊號來源 | 接到 |
| --- | --- |
| RTK 的 UART **TX** | YD-RP2040 **GP17**（UART0 RX，右側 22） |
| RTK 的 **GND** | YD-RP2040 **GND**（右側 23） |
| RTK 的 RX、VCC（3.3 V） | **不接** |
| RTK 的 micro-USB | 5 V USB 電源（RTK 由這裡供電） |
| RYLR998 TXD | YD-RP2040 **GP5**（UART1 RX，左側 7） |
| YD-RP2040 **GP4**（UART1 TX，左側 6） | RYLR998 RXD |
| RYLR998 GND | YD-RP2040 **GND**（左側 8） |
| RYLR998 VDD | 足以供應發射電流的 **3.3 V** 電源 |
| YD-RP2040 的 USB-C | 電腦（燒錄、看日誌）或現場的 5 V 電源 |

- 資料只有 RTK → RP2040 → LoRa 一個方向，所以 RTK 只要接 TX 和 GND。GP16 雖然設成 UART TX，但不接線，韌體也不會對 RTK 送資料。
- RTK 的 RX 不接，可以避免和 RTK 板上 micro-USB 的轉接晶片同時驅動 RTK RX（若兩者是同一個序列埠）。
- RTK 排針的 VCC 不接：RTK 由 micro-USB 供電，兩個電源同時接會互相衝突。**不要把 RTK 的 VCC 接到 RP2040 的 3V3。**
- RTK TX 必須是 3.3 V 訊號，接之前先用電表量 TX 對 GND，平常約 3.3 V；不要將 5 V 訊號接到 RP2040 GPIO 或 RYLR998。
- RYLR998 的 VDD 只能接 3.3 V。桌上短暫測試可用 RP2040 的 3V3（右側 36）；現場長期使用建議接獨立的 3.3 V 穩壓，若一發射 RP2040 就重開或 LoRa 沒反應，就是電流不夠。不要接 39 Vin 或 40 Vout。
- RTK、YD-RP2040、RYLR998 的 GND 全部接在一起。

現場供電示意：

```
5V 電源 ─┬─ USB-C ─────→ YD-RP2040
         ├─ micro-USB ─→ RTK
         └─ 3.3V 穩壓 ──→ RYLR998 VDD
GND 全部共地
```

換地點需要重新設定 RTK（例如基站座標）時，把 RTK 的 micro-USB 改插筆電，用 Python 設定；RP2040 照常轉發，不需要關機或切換模式。設定完記得讓 RTK 存檔，斷電後才會保留。

## Arduino IDE 燒錄

1. 用 Arduino IDE 開啟 `yd_rp2040_rtcm_rylr_sender.ino`。若尚未安裝 Arduino-Pico 核心，在「偏好設定 → 額外開發板管理員網址」加入 `https://github.com/earlephilhower/arduino-pico/releases/download/global/package_rp2040_index.json`，再從開發板管理員安裝 **Raspberry Pi Pico/RP2040/RP2350**（Earle F. Philhower）。
2. 選「工具 → 開發板 → Raspberry Pi Pico/RP2040/RP2350 → **VCC-GND YD RP2040**」。USB Stack 選 **Pico SDK**；Upload Method 選 **Default (UF2)**。Flash Size 可先用預設的 **2MB (no FS)**，若確知板上快閃記憶體容量再選相應設定。
3. 第一次燒錄：按住板上的 **BOOT / BOOTSEL**，插上 USB 或在按住時按一下 RESET，待電腦出現 `RPI-RP2` 磁碟後放開。Arduino IDE 的 Port 選 **UF2 Board**（若有顯示），按「上傳」。也可以直接把本資料夾的 [`yd_rp2040_rtcm_rylr_sender.ino.uf2`](yd_rp2040_rtcm_rylr_sender.ino.uf2) 複製到 `RPI-RP2` 磁碟。燒錄後磁碟消失、板子重新執行程式是正常現象。
4. 之後若 USB 串列埠已正常出現，通常可選該 COM 埠直接上傳；若無法自動進入燒錄模式，再重做第 3 步。

**不要選** STM32F401RCTx、STM32CubeProgrammer、DFU 或原本的 COM 串口燒錄方式。這份 sketch 不需要 Black Pill 版的 `build_opt.h`。

附上的 UF2 以 Arduino-Pico **6.3.0**、`VCC-GND YD RP2040`、預設 **2MB (no FS)** 設定編譯。若日後修改 `.ino`，請重新編譯產生新的 UF2，避免燒入舊版本。

燒錄完板子會自動重開，但 LoRa 沒有跟著重開，所以日誌會顯示 `boot=SOFT`、`lora_check=SKIPPED`（見[重開原因](#重開原因與看門狗)）。要測開機檢查，請把 RTK、YD-RP2040、LoRa 全部斷電再一起上電。

## 看 YD-RP2040 收到什麼

燒錄完成後，Windows 裝置管理員會看到 **YD-RP2040 板上 USB 的 COM 埠**。Arduino IDE 的序列監控視窗選該埠、115200 baud；或在 PowerShell 執行：

```powershell
python -m serial.tools.miniterm COM7 115200
```

將 `COM7` 換成實際埠號；按 **Ctrl+]** 離開 miniterm。打開監控視窗後會看到 `RP monitor attached mode=TRANSPARENT RtkRX=GP17 LoRaRX=GP5 LoRaTX=GP4 rtk_baud=115200 lora_baud=115200 boot=... lora_check=... pace=100/30ms`，接著每秒有一行 `RP stat ...`。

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
| `rxB` | 這一秒 GP17 從 RTK 收到的位元組數；`0` 表示沒有收到 RTK 資料 |
| `ok` / `bad` / `noise` | 這一秒 CRC 正確訊框／CRC 錯誤訊框／丟棄的非訊框資料 |
| `raw` | 這一秒收到的前 12 個原始位元組，RTCM3 通常以 `D3` 開頭 |
| `part` / `ov` | 半包逾時次數／解析緩衝區溢位累計次數 |
| `q` / `drop` | 待發送 RTCM 訊框數／開始轉送後，佇列滿時丟棄的累計訊框數（應維持 0） |
| `sent` | 已完整寫入 LoRa UART 的 RTCM 訊框累計數 |
| `txB` | 已寫入 LoRa UART 的位元組累計數 |
| `mode=TRANSPARENT` | 程式採用透傳輸出；不是模組連線或遠端收件確認 |
| `lora_check` | 開機檢查結果：`OK`／`NO_REPLY`／`running`／`SKIPPED` |

例如 `RP frame CRC=OK type=1005 ...` 代表收到並驗證一個 RTCM 訊框；`RP forward bytes=25 sent=... txB=...` 代表該訊框已完整交給 UART。`ok` 大於 0 且 `sent`、`txB` 持續增加，表示解析與 UART 輸出有運作。遠端是否收到，要看電腦接收端的 `monitor_pc.py --transparent` 顯示 `CRC=OK`。

RTK 沒資料時依日誌判斷：

| 看到的情況 | 代表什麼 |
| --- | --- |
| `rxB` 大於 0、`raw=D3 ...`、`ok` 大於 0 | 正常，RTK 的 RTCM 有進來 |
| `rxB=0` | 沒收到資料：查 RTK TX 是否接到 GP17、GND 是否共地、RTK 這個序列埠是否有輸出 |
| `rxB` 有數字但 `ok=0`、`noise` 很高 | 鮑率不對，或這個序列埠送的不是 RTCM（例如只有 NMEA） |

若 LoRa TXD 有輸入，`RP lora rxB=... text="..."` 會以文字顯示前 48 bytes（`\r`、`\n` 為換行，其他不可列印字元以 `\xHH` 表示），這些資料不會當作發送確認。

## LED 狀態

板上的普通 LED（GP25）在沒有接電腦時也能看出狀態，優先順序由上而下：

| LED | 狀態 |
| --- | --- |
| 快閃（約每秒 5 次） | 開機檢查 LoRa 沒回應（`lora_check=NO_REPLY`）：查 LoRa 3.3 V、GND、GP4 → RXD、TXD → GP5 |
| 慢閃（約每秒 1 次） | 超過 3 秒沒有收到 CRC 正確的 RTCM：RTK 沒接、還沒開始輸出，或鮑率不對 |
| 每送完一個訊框短亮一下 | 正常轉發 |

上電後前 12 秒只收 RTCM、不轉發，所以 RTK 正常時 LED 會暫時不亮，12 秒後才開始短亮。

## 開機暫停轉送

RYLR 透傳韌體上電後約 10 秒是 AT 視窗。斷電再上電時，LoRa 與 YD-RP2040 一起開機，韌體前 **12 秒**只收 RTCM 進佇列、不寫給 LoRa（佇列滿時丟最舊的）。12 秒一到，日誌顯示 `RP lora boot hold over; discarded N stale queued frames, forwarding RTCM`：佇列裡暫停期間累積的過時訊框直接丟棄、`drop` 歸零，之後只轉送最新資料。正常運作時 `drop` 應維持 0。USB 測試輸入不受此限制，可在這段時間送 AT 指令。

## 開機檢查 LoRa 有沒有電、線有沒有接對

斷電再上電後前 9 秒，韌體每 0.5 秒對 LoRa 送 `AT`（LoRa 須接 TXD → GP5）。LoRa 有 3.3 V 電、GP4 → RXD 與 TXD → GP5 都接對，才會在它的 AT 視窗內回 `+OK`。結果顯示在每秒 `RP stat` 行末的 `lora_check=`：`OK` 代表通過，`NO_REPLY` 代表 9 秒內沒回應（LED 快閃），`running` 代表還在檢查。只有 RP2040 與 LoRa 一起上電時才準確。

## 重開原因與看門狗

韌體開啟 RP2040 硬體看門狗：主迴圈卡住超過 **2 秒**就自動重開，現場不需要人去按 RESET。

開機時會判斷重開原因，顯示在 `RP monitor attached ... boot=...`：

| `boot=` | 原因 | 開機檢查與 12 秒暫停 |
| --- | --- | --- |
| `POWER_ON`、`BROWNOUT`、`GLITCH`、`UNKNOWN` | 斷電再上電或電源異常，LoRa 也跟著重開 | 照常執行 |
| `WATCHDOG`、`RESET_PIN`、`SOFT`、`DEBUG` | 看門狗、RESET 鍵或燒錄後重開，LoRa 沒有重開、早已在透傳模式 | 跳過，`lora_check=SKIPPED`，立刻開始轉發 |

跳過開機檢查是為了避免 `AT` 被透傳模式的 LoRa 當成資料發出去。注意：若 LoRa 另外供電、比 RP2040 早上電，RP2040 上電時仍會判斷為 `POWER_ON`，此時 LoRa 已過 AT 視窗，會顯示 `NO_REPLY`（LED 快閃）；現場三者共用電源同時上電就不會發生。

## 分批發送

透傳 LoRa 的緩衝有限，韌體固定每連續寫 **100 bytes** 就停 **30 ms**，讓 LoRa 把這批發射出去再送下一批。訊框可以跨批，內容與順序不變。數值是程式開頭的 `PACE_CHUNK_BYTES` 與 `PACE_GAP_MS` 常數，要改須修改後重新編譯燒錄；USB 監控視窗連上時第一行會顯示 `pace=100/30ms`。

開發時以 CRC 正確的假 RTCM 從電腦直接實測（測試模式已移除）：每秒 1225 bytes 一次寫入時，接收端每秒只剩約 137 bytes 殘段、沒有完整訊框；分批 100 / 30 時每秒 2000 與 2500 bytes 都 100% 收到、`CRC_BAD=0`。100 / 30 的上限約每秒 2580 bytes（估計本基站 MSM4 約 770～1030 bytes/s、MSM7 三頻約 1630 bytes/s），RTK 輸出更多時佇列會丟最舊的訊框（看 `drop`）。原本 STM32 上的 `rtk_slice` 用的是每段最多 240 bytes、平均 1280 bytes/s；若接上真實 RTK 後接收端掉框，可改用這組參數比較。

## 測試發射端 LoRa 有沒有發射

在 YD-RP2040 的 USB 監控視窗輸入一行文字並按 Enter（Arduino IDE 的換行設定選 **NL** 或 **Both NL & CR**），韌體會在兩個 RTCM 訊框之間把該行 + `\r\n` 寫給 LoRa，日誌顯示 `RP usb->lora text="..."` 與 `RP usb->lora done bytes=...`。一次只貼一行：Arduino IDE 會把貼上的多行併成以空格分隔的一行，模組無法辨識。此功能只在手動輸入時動作，不影響 RTCM 轉送與 `sent`。

| 輸入 | 結果 | 代表什麼 |
| --- | --- | --- |
| `AT` | `RP lora ... text="+OK\r\n"` | 發射端模組在 AT 模式（開機 10 秒內的 AT 視窗，或沒有進入透傳） |
| `hello` | 接收端 `monitor_pc.py --diagnose` 出現 `[serial] bytes/s=7 first=68 65 6c 6c 6f 0d 0a` | 發射端有發射、無線鏈路與接收端都正常 |
| 任何輸入 | 兩邊都沒有反應 | 發射端模組沒收到 GP4 資料或沒有發射：查 GP4 → LoRa RXD、3.3 V 供電、模組是否完成透傳設定 |

兩端 LoRa 的 UART 鮑率與無線配置需由組員設好。本版沒有無線忙碌回覆或硬體流控，UART 寫入成功不能證明模組完成無線發射。`drop` 只統計本程式的佇列丟棄，遠端 CRC 正確也不代表所有訊框都收到。

腳位及 USB UART 用法依據 [Arduino-Pico Serial Ports 文件](https://arduino-pico.readthedocs.io/en/latest/serial.html) 與已安裝核心的 `vccgnd_yd_rp2040` 板型定義；BOOTSEL/UF2 流程依據 [Arduino-Pico 安裝文件](https://arduino-pico.readthedocs.io/en/latest/install.html)。
