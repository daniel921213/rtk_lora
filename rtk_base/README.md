# rtk_base

`rtk_base` 用來把 GNSS 接收機切到 Base 模式，並把 RTCM 修正資料透過 `str2str` 轉發到 lora 或 network(tcp)。

此套件本身不依賴 ros

- stm 上已做開機自啟動
    - 檔案位置：`/etc/systemd/system/rtk-base-tcp.service`
    - 啟用服務：`systemctl enable rtk-base-tcp.service`
    - 停止服務：`systemctl stop rtk-base-tcp.service`
    - 手動開啟：`systemctl start rtk-base-tcp.service`
    - 查看狀態：`systemctl status rtk-base-tcp.service`

## 目錄與主要腳本

- `setting_base.py`: 入口腳本（先 `set_base()`，再 `set_server()`）
- `rtk_base.py`: Base 設定與串流主邏輯

- `setup_ros_env.sh`: 建立 `venv`、編譯 RTKLIB `str2str`、安裝 Python 依賴
- `set_vpn.py`: VPN 腳本，使用北科 vpn 發送 rtcm 時用。

## 目前程式行為（依現況）

`setting_base.py` 預設會：

1. 以固定座標設定 Base（`rtk_base.py` 內目前硬編碼）：
   - `lat(ddmm)=2502.5945000`
   - `lon(ddmm)=12132.1615000`
   - `alt=46.3`
2. 啟動：str2str 轉發

# 環境安裝（不分 ROS1/ROS2）

```bash
cd ~/ros2_ws/src/rtk_base
bash setup_ros_env.sh
source venv/bin/activate
```

`setup_ros_env.sh` 會安裝：

- `pygnssutils`
- `pyserial`
- RTKLIB 的 `str2str`（複製到 `venv/bin/str2str`）
- 其腳本名稱雖為 `setup_ros_env.sh`，但實際上是通用 Python/RTKLIB 環境初始化

# 啟動方式

使用預設值（`/dev/ttyUSB0`, `10.42.0.1`）：

```bash
cd ~/ros2_ws/src/rtk_base
source venv/bin/activate
./setting_base.py
```


# 注意事項

- `rtk_base.py` 中有 `get_setting_gps()`（可由 NTRIP 取座標）函式，但目前 `set_base()` 使用的是硬編碼座標。
- `setting_base.py` 內含 `sudo chmod 777 <port>`，執行時可能需要 sudo 權限。
- 程式會直接呼叫系統命令 `str2str`，若命令不存在請確認 `venv/bin` 在 PATH 中，或改用完整路徑。

# 疑難排解

- 找不到序列埠：
  - 檢查線材與權限，確認裝置名稱（`/dev/ttyUSB*`）。
- `set position error` / `set frequency error` 持續出現：
  - 檢查接收機是否回應 `$PLSR` 訊息，以及傳輸率是否一致（115200）。
- `str2str: not found`：
  - 重新執行 `setup_ros_env.sh`，或確認 `RTKLIB/app/str2str/gcc/str2str` 已編譯成功。

---

# RTCM + LoRa 透明傳輸測試工具

## 檔案

- `measure_rtcm_rate.py`: 量測 base RTCM source 真實輸出速率

## 依賴

- Python 3.8+
- `pyserial`

安裝：

```bash
pip install pyserial
```

## 量測 RTCM source 速率

- 評估 rtcm 資料量

```bash
python3 extras/measure_rtcm_rate.py \
  --port /dev/ttyUSB0 \
  --baud 115200 \
  --duration 600 \
  --out-dir logs/rate_test \
  --tag base_rtcm
```

輸出：

- `logs/rate_test/base_rtcm/rate_log.csv`：每秒資料量及累計資料量
- `logs/rate_test/base_rtcm/summary.json`：平均、最大、最小、P95 等統計

## 不同衛星資料傳送

```bash
systemctl stop rtk-base-tcp.service
python3 extra/rtcm_profile_rotator.py --profile A --mode tcp
```
- A:最小
- B:
- C:
- D:
- E:
- F:原始
---

## STM32 原始 RTK 資料轉發至 USART3

`stm_forward.py` 將輸入串口收到的 bytes 原封不動送到 USART3，不解碼、
不移除空白、不篩選 RTCM，也不加封包或換行。預設輸入為 `/dev/rtk_gps`
（RTK 接收機串口），輸出為 `/dev/ttySTM1`（CN2 pin8 TX、pin10 RX）。
兩端預設 115200、8N1，無流量控制；此程式只做單向轉發。

在 STM32 上執行：

```bash
python3 stm_forward.py
# 若 RTK 接收機接在其他串口：
python3 stm_forward.py --input-port /dev/ttyUSB1 --input-baud 115200
```

可用 `--output-port` 與 `--output-baud` 修改輸出。需先啟用 USART3、
確認輸入裝置存在，並停止其他讀取同一串口的程式。
輸入持續速率需小於等於輸出可承受速率，以免串口緩衝區溢位。
串口錯誤或寫入逾時會停止並回傳非零退出碼，不自動重送，避免重複資料。

要檢查 GNSS 是否持續送資料、Linux 是否寫入 UART，使用更新版腳本的 `--diagnose`。
先確認現有程序：

```bash
systemctl status stm-forward.service --no-pager
pgrep -af stm_forward.py
```

若由服務執行，先 `systemctl stop stm-forward.service`；若是手動執行，先在原視窗
按 Ctrl+C。確認原程序已停止後，從包含 `rtk_base` 的上層目錄啟動：

```bash
python3 rtk_base/stm_forward.py \
  --input-port /dev/rtk_gps --input-baud 115200 \
  --output-port /dev/ttySTM1 --output-baud 115200 --diagnose
```

終端機每約一秒印出一行，例如：

```text
[stm-forward] interval=1.00s inB=165 outB=165 totalIn=1650 totalOut=1650 raw=d3 00 13 ...
```

`inB` 是本次報告間隔從 GNSS 讀到的 bytes，`outB` 是寫入 UART 的 bytes；
`totalIn`／`totalOut` 是累計值。`raw` 是本間隔前 32 個輸入 bytes 的十六進位取樣。
這些診斷只輸出到 stderr，不加入 UART 或 TCP 的資料。`inB=0 outB=0` 表示這段時間
沒有讀到 GNSS 資料；兩者都增加代表轉送程式有收到並寫入資料。
寫入 UART 並不證明 RP2040 已收到，需配合 RP2040 的 `rxB` 判斷；資料是否為完整有效
RTCM 則看 RP2040 的 `ok`／`CRC=OK`。本診斷不解析或篩選輸入。

需要先把更新的 `stm_forward.py` 同步到 STM32 Linux，`--diagnose` 才會生效。
你目前板子的腳本位置為 `/home/root/rtk_base/stm_forward.py`。若已在
`~/rtk_base`，執行時使用 `python3 stm_forward.py ...`，不要重複加入 `rtk_base/`。
若出現 `unrecognized arguments: --diagnose`，代表執行到的腳本還是舊版。

在 Linux 先備份：

```bash
cp /home/root/rtk_base/stm_forward.py /home/root/rtk_base/stm_forward.py.before-diagnose
```

在新的 **Windows PowerShell**（不是 `root@...` 的 SSH 視窗）上傳新版：

```powershell
scp "C:\Users\user\rtk_dual_link_toolkit\rtk_base\stm_forward.py" root@192.168.10.11:/home/root/rtk_base/stm_forward.py
```

回到 Linux 的 SSH 視窗，用完整路徑執行：

```bash
python3 /home/root/rtk_base/stm_forward.py \
  --input-port /dev/rtk_gps --input-baud 115200 \
  --output-port /dev/ttySTM1 --output-baud 115200 --diagnose
```

同一個 GNSS 串口只能由這一份轉送程式讀取，避免另開 `cat` 或串口監控器搶讀。
檢查完以 Ctrl+C 停止手動程序；若原本由服務管理，再執行
`systemctl start stm-forward.service` 恢復服務。

同時保留 TCP 與 USART3 輸出（同一個程式讀取 RTK 串口）：

```bash
python3 stm_forward.py --input-port /dev/rtk_gps --tcp-port 2101
```

TCP 預設綁定 `0.0.0.0`，客戶端連至 STM32 的 `192.168.10.11:2101`。
TCP 與 USART3 都輸出原始 bytes；新連線從當下串流開始，不補送歷史資料。
最多 16 個 TCP 客戶端，每個最多緩衝 256 KiB；過慢的客戶端會斷線，
以免阻塞 USART3。TCP 僅供接收，不會把客戶端命令送回 GNSS。
STM32 使用 `stm-forward.service` 開機啟動；舊 `rtk-base-tcp.service`
保持停用，避免重複讀取 `/dev/rtk_gps`。
