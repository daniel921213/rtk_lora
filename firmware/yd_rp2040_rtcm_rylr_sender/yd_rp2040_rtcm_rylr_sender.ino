// YD-RP2040: CRC-valid RTCM3 -> preconfigured transparent LoRa UART.
// LoRa UART carries only original RTCM bytes: no command or extra framing.
// Exceptions: a line typed on USB Serial is written to LoRa between frames (test),
// and after a power-on RTCM is held for LORA_BOOT_HOLD_MS (LoRa AT window).
// UART0 GP17 receives the RTK; UART1 GP5/GP4 connects to LoRa.
// USB Serial is the separate diagnostic output. No USB host is required to run.

#include <Arduino.h>
#include <stdarg.h>
#include <string.h>

// Arduino-Pico core; board: VCC-GND YD RP2040.
// RTK TX -> GP17 (UART0 RX). GP16 (UART0 TX) is configured but left unwired.
// LoRa TXD -> GP5 (UART1 RX); GP4 (UART1 TX) -> LoRa RXD.
// PC debug logs use the board's USB port (CDC), not a GPIO or USB-TTL adapter.
// Common GND is required. All GPIO signals and the RYLR998 supply are 3.3 V.
//
// 接線說明（圖中排針位置）：
//   RTK TX -> GP17（右 22）；RTK GND -> GND（右 23）。RTK 的 RX、VCC 不接。
//   RTK 用自己的 micro-USB 供電；換地點時筆電接 micro-USB 設定 RTK。
//   LoRa TXD -> GP5（左 7）；GP4（左 6）-> LoRa RXD；LoRa GND -> GND（左 8）。
//   USB 線接電腦即可查看除錯訊息，不占用 RTK 的 UART。

// 編譯期檢查：防止誤用 STM32 的板型與腳位。
#if !defined(ARDUINO_ARCH_RP2040) || !defined(ARDUINO_YD_RP2040)
#error "Select Raspberry Pi Pico/RP2040 -> VCC-GND YD RP2040 (Arduino-Pico core)"
#endif

// RP2040 的兩組硬體 UART；Serial 是獨立的 USB CDC 日誌埠。
auto &RtkPort = Serial1;   // UART0: GP17 RX / GP16 TX
auto &LoraPort = Serial2;  // UART1: GP5 RX / GP4 TX

// ----------------------------- 參數設定 -------------------------------------
static constexpr uint32_t RTK_BAUD = 115200;         // RTK 輸出 RTCM 的鮑率
static constexpr uint32_t LORA_BAUD = 115200;        // LoRa 透傳 UART 的鮑率
static constexpr pin_size_t RTK_RX_PIN = 17;
static constexpr pin_size_t RTK_TX_PIN = 16;         // 未接線；UART0 仍需指定 TX 腳
static constexpr pin_size_t LORA_RX_PIN = 5;
static constexpr pin_size_t LORA_TX_PIN = 4;
static constexpr uint16_t MAX_RTCM_FRAME = 1029; // 3 header + 1023 data + 3 CRC
static constexpr uint8_t TX_BYTES_PER_LOOP = 32; // Scheduling limit, not an RF packet size.
static constexpr uint8_t FRAME_QUEUE_CAPACITY = 32;  // RTCM 訊框佇列容量（戶外一秒可能超過 8 個訊息）
static constexpr uint32_t RTCM_PARTIAL_TIMEOUT_MS = 3000; // 半包資料多久沒更新就丟棄
static constexpr uint32_t LORA_BOOT_HOLD_MS = 12000; // 開機後暫不送 RTCM，避開 LoRa 的 AT 視窗
static constexpr uint32_t LORA_PROBE_UNTIL_MS = 9000; // 開機檢查：此時間內持續對 LoRa 送 AT
static constexpr uint32_t LORA_PROBE_INTERVAL_MS = 500;
static constexpr uint32_t DEBUG_REPORT_MS = 1000;    // 統計報告輸出週期
static constexpr uint8_t DEBUG_SAMPLE_BYTES = 12;    // 除錯時印出的原始位元組數
static constexpr uint8_t DEBUG_FRAME_LINES_PER_REPORT = 4; // 每週期最多印幾行訊框資訊
static constexpr uint8_t DEBUG_QUEUE_CAPACITY = 8;   // 除錯訊息佇列行數
static constexpr uint8_t RADIO_SAMPLE_BYTES = 48;    // LoRa 回傳資料以文字顯示的長度
static constexpr uint8_t CONSOLE_LINE_BYTES = 120;   // USB 測試輸入一行的最大長度
static constexpr uint32_t RTK_SILENCE_MS = 3000;     // 超過這麼久沒有 CRC 正確的訊框，LED 慢閃
static constexpr uint32_t LED_SLOW_BLINK_MS = 500;   // 慢閃半週期：沒收到 RTK 的 RTCM
static constexpr uint32_t LED_FAST_BLINK_MS = 100;   // 快閃半週期：開機檢查 LoRa 沒回應
static constexpr uint32_t WATCHDOG_MS = 2000;        // 主迴圈卡住超過這麼久就自動重開
// Arduino-Pico 的 YD-RP2040 variant 將普通板載 LED 定義在 GP25。
static constexpr pin_size_t LED_PIN = 25;

// 一個完整的 RTCM3 訊框（含 3 bytes 標頭與 3 bytes CRC）。
struct RtcmFrame {
  uint16_t length;
  uint8_t bytes[MAX_RTCM_FRAME];
};

// ----------------------------- 發送佇列 -------------------------------------
// 環形佇列：queueHead 指向最舊的訊框，queueCount 為目前數量。
static RtcmFrame frameQueue[FRAME_QUEUE_CAPACITY];
static uint8_t queueHead = 0;
static uint8_t queueCount = 0;
// 正在寫入 UART 的訊框；即使 UART 暫時沒空間，也會保留其剩餘資料。
static RtcmFrame activeFrame;
static bool activeFrameValid = false;
static bool activeIsConsole = false; // activeFrame 是 USB 測試文字而非 RTCM
static uint16_t activeOffset = 0; // Bytes already written to the UART.

// ----------------------------- USB 測試輸入 ---------------------------------
// 序列監控視窗輸入的一行文字，按 Enter 後在兩個 RTCM 訊框之間送給 LoRa。
static char consoleLine[CONSOLE_LINE_BYTES];
static uint8_t consoleLength = 0;
static bool consoleReady = false;

// ----------------------------- 分批發送 -------------------------------------
// 透傳 LoRa 的緩衝有限：1225 bytes 一次寫入只剩約 137 bytes 送出。實測每 100 bytes 停 30 ms，
// 每秒 2000 與 2500 bytes 都完整收到；上限約 100 / (8.7 + 30) ms ≈ 2580 bytes/s。
static constexpr uint16_t PACE_CHUNK_BYTES = 100; // 每批連續寫入的 bytes
static constexpr uint32_t PACE_GAP_MS = 30;       // 每批之間的停頓，讓 LoRa 發射
static uint16_t paceWrittenInChunk = 0;
static uint32_t lastLoraTxMs = 0;

// ----------------------------- RTCM 解析 ------------------------------------
// 從 RTK 收到但尚未組成完整訊框的資料。
static uint8_t parseBuffer[MAX_RTCM_FRAME];
static uint16_t parseLength = 0;
static uint32_t lastRtcmByteMs = 0;   // 最後一次收到 RTK 位元組的時間
static uint32_t lastValidFrameMs = 0; // 最後一個 CRC 正確訊框的時間（LED 判斷用）

// ----------------------------- 統計計數器 -----------------------------------
static uint32_t validFrames = 0;          // CRC 正確的訊框數
static uint32_t badCrcFrames = 0;         // CRC 錯誤的訊框數
static uint32_t droppedFrames = 0;        // 佇列滿被丟棄的訊框數
static uint32_t framesForwarded = 0; // Complete frames submitted to the UART.
static uint32_t uartTxBytes = 0;      // Bytes submitted to the UART, not a radio ACK.
static uint32_t radioRxBytes = 0;
static uint32_t lastReportedRadioBytes = 0;
static uint8_t radioSample[RADIO_SAMPLE_BYTES];
static uint8_t radioSampleLength = 0;
static uint32_t rtkBytes = 0;             // 從 RTK 收到的總位元組數
static uint32_t discardedInputBytes = 0;  // 不屬於任何訊框而被丟掉的位元組（雜訊）
static uint32_t partialResets = 0;        // 半包逾時被清除的次數
static uint32_t parseOverflows = 0;       // 解析緩衝區溢位次數
static uint32_t debugSkippedLines = 0;    // 除錯佇列滿或訊息過長而略過的行數

// ----------------------------- 除錯輸出 -------------------------------------
// 一行待輸出的除錯訊息（已含 \r\n）。
struct DebugLine {
  uint16_t length;
  char bytes[320];
};
// 除錯訊息環形佇列；debugOffset 為目前這行已寫出的位置。
static DebugLine debugQueue[DEBUG_QUEUE_CAPACITY];
static uint8_t debugHead = 0;
static uint8_t debugCount = 0;
static uint16_t debugOffset = 0;
static bool debugUsbConnected = false;
// 每個報告週期內收到的前幾個原始位元組，用來檢查 RTK 送來的是否為 RTCM。
static uint8_t inputSample[DEBUG_SAMPLE_BYTES];
static uint8_t inputSampleLength = 0;
static uint8_t frameLinesThisReport = 0;
// 上次報告時的計數值，用來計算「本週期」的增量。
static uint32_t lastDebugReportMs = 0;
static uint32_t lastReportedRtkBytes = 0;
static uint32_t lastReportedValidFrames = 0;
static uint32_t lastReportedBadCrcFrames = 0;
static uint32_t lastReportedDiscardedBytes = 0;
static uint32_t lastReportedPartialResets = 0;

static uint32_t ledPulseUntilMs = 0;

// 開機檢查 LoRa 是否有電且接線正確。
enum LoraCheck : uint8_t {
  LORA_CHECK_RUNNING, // 檢查中
  LORA_CHECK_OK,      // 收到 +OK
  LORA_CHECK_NO_REPLY,// 逾時沒有回應
  LORA_CHECK_SKIPPED, // 不是斷電重開：LoRa 沒跟著重開，不檢查
};
static LoraCheck loraCheck = LORA_CHECK_RUNNING;
static uint32_t loraCheckOkMs = 0;
static uint32_t lastLoraProbeMs = 0;
static uint8_t loraOkMatched = 0; // 目前已依序比對到 "+OK" 的字元數

static const char *loraCheckText() {
  switch (loraCheck) {
    case LORA_CHECK_OK: return "OK";
    case LORA_CHECK_NO_REPLY: return "NO_REPLY";
    case LORA_CHECK_SKIPPED: return "SKIPPED";
    default: return "running";
  }
}

// ----------------------------- 重開原因 -------------------------------------
// 斷電再上電時 LoRa 也跟著重開，需要開機檢查並避開它的 AT 視窗；
// 看門狗、RESET 鍵或燒錄後的重開，LoRa 早已在透傳模式，直接轉發。
static bool coldBoot = true;
static const char *bootReasonText = "UNKNOWN";

static void readResetReason() {
  switch (rp2040.getResetReason()) {
    case RP2040::PWRON_RESET: bootReasonText = "POWER_ON"; coldBoot = true; break;
    case RP2040::BROWNOUT_RESET: bootReasonText = "BROWNOUT"; coldBoot = true; break;
    case RP2040::GLITCH_RESET: bootReasonText = "GLITCH"; coldBoot = true; break;
    case RP2040::WDT_RESET: bootReasonText = "WATCHDOG"; coldBoot = false; break;
    case RP2040::RUN_PIN_RESET: bootReasonText = "RESET_PIN"; coldBoot = false; break;
    case RP2040::SOFT_RESET: bootReasonText = "SOFT"; coldBoot = false; break;
    case RP2040::DEBUG_RESET: bootReasonText = "DEBUG"; coldBoot = false; break;
    default: bootReasonText = "UNKNOWN"; coldBoot = true; break; // 不確定時照斷電處理
  }
}

// Queue complete lines; pumpDebug sends only what fits in USB CDC's TX buffer.
// 類似 printf：把格式化後的訊息加上 \r\n 放進除錯佇列。
// 佇列已滿或訊息過長時直接略過並計數，絕不阻塞主迴圈。
static void debugf(const char *format, ...) {
  if (debugCount == DEBUG_QUEUE_CAPACITY) {
    ++debugSkippedLines;
    return;
  }
  // 取得佇列尾端的空位。
  DebugLine &line = debugQueue[(debugHead + debugCount) % DEBUG_QUEUE_CAPACITY];
  va_list args;
  va_start(args, format);
  // 預留 2 bytes 給 \r\n。
  const int length = vsnprintf(line.bytes, sizeof(line.bytes) - 2, format, args);
  va_end(args);
  if (length < 0 || length >= static_cast<int>(sizeof(line.bytes) - 2)) {
    ++debugSkippedLines;
    return;
  }
  line.bytes[length] = '\r';
  line.bytes[length + 1] = '\n';
  line.length = static_cast<uint16_t>(length + 2);
  ++debugCount;
}

// 每次 loop 呼叫一次：只寫入 TX 緩衝區目前有空間的量，
// 一行沒寫完就記住 debugOffset，下一輪再繼續。
static void pumpDebug() {
  // USB 監控視窗尚未開啟時清掉舊日誌，讓 RTCM/LoRa 繼續運作。
  if (!Serial.dtr()) {
    debugHead = 0;
    debugCount = 0;
    debugOffset = 0;
    debugUsbConnected = false;
    return;
  }
  if (!debugUsbConnected) {
    debugUsbConnected = true;
    debugHead = 0;
    debugCount = 0;
    debugOffset = 0;
    debugf("RP monitor attached mode=TRANSPARENT RtkRX=GP%u LoRaRX=GP%u LoRaTX=GP%u rtk_baud=%lu lora_baud=%lu boot=%s lora_check=%s pace=%u/%ums",
           static_cast<unsigned>(RTK_RX_PIN),
           static_cast<unsigned>(LORA_RX_PIN), static_cast<unsigned>(LORA_TX_PIN),
           static_cast<unsigned long>(RTK_BAUD), static_cast<unsigned long>(LORA_BAUD),
           bootReasonText, loraCheckText(),
           static_cast<unsigned>(PACE_CHUNK_BYTES), static_cast<unsigned>(PACE_GAP_MS));
  }
  if (!debugCount) {
    return;
  }
  const int freeBytes = Serial.availableForWrite();
  if (freeBytes <= 0) {
    return;
  }
  DebugLine &line = debugQueue[debugHead];
  const size_t remaining = line.length - debugOffset;
  const size_t chunk = remaining < static_cast<size_t>(freeBytes)
                           ? remaining : static_cast<size_t>(freeBytes);
  debugOffset += Serial.write(
      reinterpret_cast<const uint8_t *>(line.bytes + debugOffset), chunk);
  // 整行寫完，移到下一行。
  if (debugOffset == line.length) {
    debugHead = (debugHead + 1) % DEBUG_QUEUE_CAPACITY;
    --debugCount;
    debugOffset = 0;
  }
}

// 印出一個訊框的摘要：CRC 結果、RTCM 訊息類型、長度與前幾個位元組。
// 每個報告週期最多印 DEBUG_FRAME_LINES_PER_REPORT 行，避免洗版。
static void logFrame(const uint8_t *bytes, uint16_t length, bool valid) {
  if (frameLinesThisReport >= DEBUG_FRAME_LINES_PER_REPORT) {
    return;
  }
  ++frameLinesThisReport;
  // 轉成 "D3 00 13 ..." 形式的十六進位字串。
  char hex[DEBUG_SAMPLE_BYTES * 3];
  size_t used = 0;
  const uint8_t count = length < DEBUG_SAMPLE_BYTES ? length : DEBUG_SAMPLE_BYTES;
  for (uint8_t i = 0; i < count; ++i) {
    used += snprintf(hex + used, sizeof(hex) - used, "%s%02X",
                     i ? " " : "", bytes[i]);
  }
  hex[used] = '\0';
  // RTCM 訊息類型為資料區的前 12 bits（byte 3 全部 + byte 4 高 4 bits），
  // 例如 1005、1074、1124 等。
  const unsigned type = length >= 8 ?
      (static_cast<unsigned>(bytes[3]) << 4) | (bytes[4] >> 4) : 0;
  debugf("RP frame CRC=%s type=%u bytes=%u head=%s",
         valid ? "OK" : "BAD", type, static_cast<unsigned>(length), hex);
}


// Per-second rxB/ok/bad/noise/part; cumulative ov/drop/sent/txB/skipped.
// sent counts complete RTCM frames written to UART, not RF packets or receipts.
// mode describes this sketch's protocol; it cannot probe the radio's firmware.
static void reportDiagnostics(uint32_t now) {
  if ((uint32_t)(now - lastDebugReportMs) < DEBUG_REPORT_MS) {
    return;
  }
  char hex[DEBUG_SAMPLE_BYTES * 3];
  size_t used = 0;
  for (uint8_t i = 0; i < inputSampleLength; ++i) {
    used += snprintf(hex + used, sizeof(hex) - used, "%s%02X",
                     i ? " " : "", inputSample[i]);
  }
  hex[used] = '\0';
  debugf("RP stat rxB=%lu ok=%lu bad=%lu noise=%lu part=%lu ov=%lu q=%u drop=%lu sent=%lu txB=%lu mode=TRANSPARENT raw=%s skipped=%lu lora_check=%s",
         static_cast<unsigned long>(rtkBytes - lastReportedRtkBytes),
         static_cast<unsigned long>(validFrames - lastReportedValidFrames),
         static_cast<unsigned long>(badCrcFrames - lastReportedBadCrcFrames),
         static_cast<unsigned long>(discardedInputBytes - lastReportedDiscardedBytes),
         static_cast<unsigned long>(partialResets - lastReportedPartialResets),
         static_cast<unsigned long>(parseOverflows),
         static_cast<unsigned>(queueCount),
         static_cast<unsigned long>(droppedFrames),
         static_cast<unsigned long>(framesForwarded),
         static_cast<unsigned long>(uartTxBytes),
         inputSampleLength ? hex : "-",
         static_cast<unsigned long>(debugSkippedLines), loraCheckText());
  if (radioRxBytes != lastReportedRadioBytes) {
    // 以文字顯示 LoRa 回覆（例如 +OK）：可列印字元原樣，其餘以跳脫字元表示。
    char text[RADIO_SAMPLE_BYTES * 4 + 1];
    used = 0;
    for (uint8_t i = 0; i < radioSampleLength; ++i) {
      const uint8_t value = radioSample[i];
      if (value == '\r') {
        used += snprintf(text + used, sizeof(text) - used, "\\r");
      } else if (value == '\n') {
        used += snprintf(text + used, sizeof(text) - used, "\\n");
      } else if (value >= 0x20 && value < 0x7F && value != '\\' && value != '"') {
        text[used++] = static_cast<char>(value);
      } else {
        used += snprintf(text + used, sizeof(text) - used, "\\x%02X", value);
      }
    }
    text[used] = '\0';
    debugf("RP lora rxB=%lu text=\"%s\"",
           static_cast<unsigned long>(radioRxBytes - lastReportedRadioBytes), text);
  }
  lastReportedRtkBytes = rtkBytes;
  lastReportedValidFrames = validFrames;
  lastReportedBadCrcFrames = badCrcFrames;
  lastReportedDiscardedBytes = discardedInputBytes;
  lastReportedPartialResets = partialResets;
  lastReportedRadioBytes = radioRxBytes;
  inputSampleLength = 0;
  radioSampleLength = 0;
  frameLinesThisReport = 0;
  lastDebugReportMs = now;
}

// RTCM3 使用的 CRC-24Q（多項式 0x1864CFB，初始值 0），逐位元計算。
static uint32_t crc24q(const uint8_t *data, uint16_t length) {
  uint32_t crc = 0;
  for (uint16_t i = 0; i < length; ++i) {
    crc ^= static_cast<uint32_t>(data[i]) << 16;
    for (uint8_t bit = 0; bit < 8; ++bit) {
      crc <<= 1;
      if (crc & 0x1000000UL) {
        crc ^= 0x1864CFBUL;
      }
    }
  }
  return crc & 0xFFFFFFUL;
}

// 把校驗通過的訊框複製進發送佇列。
static void enqueueFrame(const uint8_t *bytes, uint16_t length) {
  if (queueCount == FRAME_QUEUE_CAPACITY) {
    // An old correction is less useful than a new one when the radio is slow.
    // 佇列已滿：丟掉最舊的一筆，讓位給最新的修正資料。
    queueHead = (queueHead + 1) % FRAME_QUEUE_CAPACITY;
    --queueCount;
    ++droppedFrames;
  }
  const uint8_t tail = (queueHead + queueCount) % FRAME_QUEUE_CAPACITY;
  frameQueue[tail].length = length;
  memcpy(frameQueue[tail].bytes, bytes, length);
  ++queueCount;
}

// 丟掉 parseBuffer 開頭的位元組，直到下一個 0xD3 前導碼（從 index 1 開始找），
// 用於重新同步。找不到就整個緩衝區清空。
static void discardUntilNextPreamble() {
  uint16_t next = 1;
  while (next < parseLength && parseBuffer[next] != 0xD3) {
    ++next;
  }
  if (next < parseLength) {
    discardedInputBytes += next;
    parseLength -= next;
    memmove(parseBuffer, parseBuffer + next, parseLength);
  } else {
    discardedInputBytes += parseLength;
    parseLength = 0;
  }
}

// 從 parseBuffer 中盡量解析出完整的 RTCM3 訊框。
// RTCM3 訊框格式：
//   byte 0      : 0xD3 前導碼
//   byte 1~2    : 高 6 bits 保留（須為 0），低 10 bits 為資料長度 N
//   byte 3~N+2  : 資料
//   最後 3 bytes: CRC-24Q
// 資料不足時直接 return，等更多位元組進來再繼續。
static void parseAvailableRtcm() {
  while (parseLength) {
    // 開頭不是前導碼：跳到下一個 0xD3。
    if (parseBuffer[0] != 0xD3) {
      discardUntilNextPreamble();
      continue;
    }
    // 還沒收齊 3 bytes 標頭。
    if (parseLength < 3) {
      return;
    }
    // 保留位元不為 0，代表這個 0xD3 不是真正的訊框開頭。
    if ((parseBuffer[1] & 0xFC) != 0) {
      discardUntilNextPreamble();
      continue;
    }
    const uint16_t payloadLength =
        (static_cast<uint16_t>(parseBuffer[1] & 0x03) << 8) | parseBuffer[2];
    // 完整訊框長度 = 3 bytes 標頭 + 資料 + 3 bytes CRC。
    const uint16_t frameLength = payloadLength + 6;
    if (parseLength < frameLength) {
      return;
    }
    const uint32_t receivedCrc =
        (static_cast<uint32_t>(parseBuffer[frameLength - 3]) << 16) |
        (static_cast<uint32_t>(parseBuffer[frameLength - 2]) << 8) |
        parseBuffer[frameLength - 1];
    if (crc24q(parseBuffer, frameLength - 3) == receivedCrc) {
      // CRC 正確：放入發送佇列，並把這個訊框從緩衝區移除。
      logFrame(parseBuffer, frameLength, true);
      enqueueFrame(parseBuffer, frameLength);
      ++validFrames;
      lastValidFrameMs = millis();
      parseLength -= frameLength;
      if (parseLength) {
        memmove(parseBuffer, parseBuffer + frameLength, parseLength);
      }
    } else {
      // CRC 錯誤：可能是假的 0xD3，只丟掉到下一個前導碼為止，
      // 避免把後面真正的訊框一起丟掉。
      logFrame(parseBuffer, frameLength, false);
      ++badCrcFrames;
      discardUntilNextPreamble();
    }
  }
}

// 從 RTK UART 讀取 RTCM 位元組並送入解析器。
static void pollRtk() {
  // 每輪最多處理 512 bytes，讓 UART 輸出與 USB 日誌也能獲得處理時間。
  for (uint16_t i = 0; i < 512 && RtkPort.available() > 0; ++i) {
    const int value = RtkPort.read();
    if (value < 0) {
      break;
    }
    const uint32_t now = millis();
    ++rtkBytes;
    // 收集本週期前幾個原始位元組，供統計報告顯示。
    if (inputSampleLength < DEBUG_SAMPLE_BYTES) {
      inputSample[inputSampleLength++] = static_cast<uint8_t>(value);
    }
    // 若上一筆半包資料太久沒有後續，視為斷掉的訊框，直接清掉。
    if (parseLength && (uint32_t)(now - lastRtcmByteMs) > RTCM_PARTIAL_TIMEOUT_MS) {
      parseLength = 0;
      ++partialResets;
    }
    lastRtcmByteMs = now;
    if (parseLength < MAX_RTCM_FRAME) {
      parseBuffer[parseLength++] = static_cast<uint8_t>(value);
      parseAvailableRtcm();
    } else {
      // 理論上不會發生（解析器會即時消化），保險起見清空重來。
      parseLength = 0;
      ++parseOverflows;
    }
  }
}

// Drain and sample raw LoRa RX bytes for USB diagnostics only.
// Received bytes never act as an acknowledgement or get copied to LoRa TX.
static void pollRadio() {
  for (uint16_t i = 0; i < 128 && LoraPort.available() > 0; ++i) {
    const int value = LoraPort.read();
    if (value < 0) {
      break;
    }
    ++radioRxBytes;
    if (radioSampleLength < RADIO_SAMPLE_BYTES) {
      radioSample[radioSampleLength++] = static_cast<uint8_t>(value);
    }
    if (loraCheck == LORA_CHECK_RUNNING) {
      static const char kOk[] = "+OK";
      loraOkMatched = value == kOk[loraOkMatched] ? loraOkMatched + 1 : (value == '+' ? 1 : 0);
      if (loraOkMatched == 3) {
        loraCheck = LORA_CHECK_OK;
        loraCheckOkMs = millis();
        debugf("RP lora check OK: +OK at %lu ms (LoRa powered, GP4->RXD and TXD->GP5 wired)",
               static_cast<unsigned long>(loraCheckOkMs));
      }
    }
  }
}

// 開機檢查：上電後 LORA_PROBE_UNTIL_MS 內每 0.5 秒送 AT。LoRa 有電且兩條 UART 線
// 都接對，才會在它的 AT 視窗內回 +OK。只有 RP2040 與 LoRa 一起上電時才有意義，
// 所以只在斷電重開時檢查；其他重開在 setup() 設為 SKIPPED，不會把 AT 當資料發出去。
static void probeLora(uint32_t now) {
  if (loraCheck != LORA_CHECK_RUNNING) {
    return;
  }
  if (now >= LORA_PROBE_UNTIL_MS) {
    loraCheck = LORA_CHECK_NO_REPLY;
    debugf("RP lora check NO_REPLY: no +OK in %lu ms; check LoRa VDD=3.3V, GND, GP4->RXD, TXD->GP5",
           static_cast<unsigned long>(LORA_PROBE_UNTIL_MS));
    return;
  }
  if (activeFrameValid || (uint32_t)(now - lastLoraProbeMs) < LORA_PROBE_INTERVAL_MS) {
    return;
  }
  lastLoraProbeMs = now;
  LoraPort.write(reinterpret_cast<const uint8_t *>("AT\r\n"), 4);
}

// RYLR 透傳韌體上電後約 10 秒是 AT 視窗；LoRa 與 RP2040 同時上電，
// 這段期間 RTCM 只進佇列不寫給 LoRa（佇列滿時丟最舊的），USB 測試輸入不受限制。
// 暫停結束時清掉佇列：裡面是過時的修正資料，補送只會讓最新資料延遲；
// drop 也從開始轉送後才計算，正常運作時應維持 0。
// 不是斷電重開時 setup() 直接把 bootHoldOver 設為 true，不暫停。
static bool bootHoldOver = false;

static bool loraBootWindowOver() {
  if (!bootHoldOver && millis() >= LORA_BOOT_HOLD_MS) {
    bootHoldOver = true;
    debugf("RP lora boot hold over; discarded %u stale queued frames, forwarding RTCM",
           static_cast<unsigned>(queueCount));
    queueHead = 0;
    queueCount = 0;
    droppedFrames = 0;
  }
  return bootHoldOver;
}

// 讀取 USB 監控視窗輸入的一行測試文字；CR 或 LF 結束一行，空行忽略。
// 上一行還沒送出前不再讀取，其餘輸入留在 USB 緩衝區。
static void pollUsbConsole() {
  while (!consoleReady && Serial.available() > 0) {
    const int value = Serial.read();
    if (value < 0) {
      break;
    }
    if (value == '\r' || value == '\n') {
      consoleReady = consoleLength > 0;
    } else if (consoleLength < CONSOLE_LINE_BYTES) {
      consoleLine[consoleLength++] = static_cast<char>(value);
    }
  }
}

// Write the original validated RTCM bytes to the transparent UART.
// Check space for every byte: Arduino-Pico availableForWrite() reports 0 or 1.
// Keep a partially written frame until complete, so frames cannot interleave.
static void sendNextChunk() {
  if (!activeFrameValid) {
    if (consoleReady) {
      // 只送該行加 \r\n：AT 視窗內的模組要收到乾淨的 AT 開頭。
      memcpy(activeFrame.bytes, consoleLine, consoleLength);
      activeFrame.bytes[consoleLength] = '\r';
      activeFrame.bytes[consoleLength + 1] = '\n';
      activeFrame.length = consoleLength + 2;
      activeIsConsole = true;
      debugf("RP usb->lora text=\"%.*s\"", static_cast<int>(consoleLength), consoleLine);
      consoleLength = 0;
      consoleReady = false;
    } else if (queueCount == 0 || !loraBootWindowOver()) {
      return;
    } else {
      activeFrame.length = frameQueue[queueHead].length;
      memcpy(activeFrame.bytes, frameQueue[queueHead].bytes, activeFrame.length);
      queueHead = (queueHead + 1) % FRAME_QUEUE_CAPACITY;
      --queueCount;
      activeIsConsole = false;
    }
    activeOffset = 0;
    activeFrameValid = true;
  }

  for (uint8_t i = 0; i < TX_BYTES_PER_LOOP && activeOffset < activeFrame.length; ++i) {
    // 線路閒置超過間隔就算新的一批；這批寫滿就先停，等 LoRa 把它發射出去。
    if ((uint32_t)(millis() - lastLoraTxMs) >= PACE_GAP_MS) {
      paceWrittenInChunk = 0;
    }
    if (paceWrittenInChunk >= PACE_CHUNK_BYTES) {
      return;
    }
    if (LoraPort.availableForWrite() <= 0 ||
        LoraPort.write(activeFrame.bytes[activeOffset]) != 1) {
      return;
    }
    ++activeOffset;
    ++uartTxBytes;
    ++paceWrittenInChunk;
    lastLoraTxMs = millis();
  }
  if (activeOffset == activeFrame.length) {
    activeFrameValid = false;
    if (activeIsConsole) {
      debugf("RP usb->lora done bytes=%u", static_cast<unsigned>(activeFrame.length));
      return;
    }
    ++framesForwarded;
    ledPulseUntilMs = millis() + 35;
    debugf("RP forward bytes=%u sent=%lu txB=%lu",
           static_cast<unsigned>(activeFrame.length),
           static_cast<unsigned long>(framesForwarded),
           static_cast<unsigned long>(uartTxBytes));
  }
}

// GP25 狀態燈，優先順序由上而下：
//   快閃：開機檢查 LoRa 沒回應（NO_REPLY）
//   慢閃：超過 RTK_SILENCE_MS 沒有 CRC 正確的 RTCM（RTK 沒接、沒送或鮑率不對）
//   短亮：每個完整訊框寫入 LoRa UART（正常轉發）
static void updateLed(uint32_t now) {
  bool on;
  if (loraCheck == LORA_CHECK_NO_REPLY) {
    on = (now / LED_FAST_BLINK_MS) % 2;
  } else if ((uint32_t)(now - lastValidFrameMs) > RTK_SILENCE_MS) {
    on = (now / LED_SLOW_BLINK_MS) % 2;
  } else {
    on = (int32_t)(ledPulseUntilMs - now) > 0;
  }
  digitalWrite(LED_PIN, on ? HIGH : LOW);
}

void setup() {
  readResetReason();
  pinMode(LED_PIN, OUTPUT);
  digitalWrite(LED_PIN, LOW);
  Serial.begin(115200); // USB CDC: never wait for a host.
  RtkPort.setRX(RTK_RX_PIN);
  RtkPort.setTX(RTK_TX_PIN);
  RtkPort.setFIFOSize(2048);
  LoraPort.setRX(LORA_RX_PIN);
  LoraPort.setTX(LORA_TX_PIN);
  LoraPort.setFIFOSize(256);
  RtkPort.begin(RTK_BAUD, SERIAL_8N1);
  LoraPort.begin(LORA_BAUD, SERIAL_8N1);
  if (!coldBoot) {
    // LoRa 沒有跟著重開：不送 AT、不暫停，直接轉發。
    loraCheck = LORA_CHECK_SKIPPED;
    bootHoldOver = true;
  }
  lastDebugReportMs = millis();
  debugf("RP boot mode=TRANSPARENT RtkRX=GP%u LoRaRX=GP%u LoRaTX=GP%u rtk_baud=%lu lora_baud=%lu boot=%s%s",
         static_cast<unsigned>(RTK_RX_PIN),
         static_cast<unsigned>(LORA_RX_PIN), static_cast<unsigned>(LORA_TX_PIN),
         static_cast<unsigned long>(RTK_BAUD), static_cast<unsigned long>(LORA_BAUD),
         bootReasonText, coldBoot ? "" : " (skip LoRa check and boot hold)");
  // The radio must already be configured for transparent operation.
  rp2040.wdt_begin(WATCHDOG_MS);
}

void loop() {
  rp2040.wdt_reset();
  pollRtk();
  pollRadio();
  pollUsbConsole();
  const uint32_t now = millis();
  if (parseLength && (uint32_t)(now - lastRtcmByteMs) > RTCM_PARTIAL_TIMEOUT_MS) {
    parseLength = 0;
    ++partialResets;
  }
  probeLora(now);
  loraBootWindowOver(); // 12 秒一到就切換，不必等下一個訊框進來
  sendNextChunk();
  updateLed(now);
  reportDiagnostics(now);
  pumpDebug();
}
