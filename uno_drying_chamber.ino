#include <SoftwareSerial.h>
#include <Adafruit_MAX31855.h>
#define SIM_NO_UART_BRIDGE 1 // 1 = симуляція Mokxi без мосту UART, 0 = реальне залізо (маршрут Б)
#define SIM_SCENARIO       1   // 1 = сценарій 33 події (3 режими), 0 = реальний датчик MAX31855

Adafruit_MAX31855 sensor(13, 10, 12);   // CLK, CS, DO

SoftwareSerial esp(6, 7);   // RX = 6, TX = 7
const byte LED = 8;         // LED на піні 8

const char DEVICE_ID[] = "uno1-max31855";
const float SETPOINT = 60.0, ON_DEV = 5.0, OFF_DEV = 4.0;

#if SIM_SCENARIO
const unsigned long HOLD = 6000, SEND_EVERY = 2000, RETRY_EVERY = 5000;
// 33 події: 10 (норма) -> 12 (аварія) -> 11 (відновлення)
const float SCENARIO[] = {
  // Норма (58.0..62.0 C)
  59.5, 60.0, 60.5, 61.2, 62.0, 61.0, 59.0, 58.5, 60.2, 61.5,
  // Аварія (> 65.0 C)
  65.5, 66.2, 67.0, 68.4, 69.1, 70.5, 70.0, 69.2, 68.0, 67.5, 66.8, 66.0,
  // Відновлення (<= 64.0 C для зняття тривоги)
  64.5, 64.0, 63.5, 62.8, 62.0, 61.2, 60.5, 60.0, 59.8, 59.5, 60.1
};
const byte SCENARIO_LEN = sizeof(SCENARIO) / sizeof(SCENARIO[0]);
byte scenIdx = 0;
#else
const unsigned long HOLD = 60000, SEND_EVERY = 30000, RETRY_EVERY = 5000;
#endif

bool alarmOn = false, muted = false, deviating = false, reported = false, emitted = false;
unsigned long devStart = 0, lastSend = 0, lastRead = 0, lastAlarmTry = 0;
unsigned long eventSeq = 0;
float temp = NAN;
char cmdId[16] = "", lastId[16] = "";
bool cmdReady = false;
char body[200];
char req[320];

// Перевіряє, чи містить command_id лише [A-Za-z0-9_-]
bool isValidCmdId(const char* id) {
  if (!id || !id[0]) return false;
  for (byte i = 0; id[i]; i++) {
    char c = id[i];
    bool ok = (c >= 'A' && c <= 'Z') ||
              (c >= 'a' && c <= 'z') ||
              (c >= '0' && c <= '9') ||
              c == '_' || c == '-';
    if (!ok) return false;
  }
  return true;
}

// шукає у вхідному потоці команду GET /mute/<id>
void listen(char c) {
  static const char key[] = "GET /mute/";
  static byte k = 0, n = 0;
  static bool cap = false;
  if (cap) {
    if (c == ' ' || c == '\r' || c == '\n') {
      cap = false;
      cmdReady = n > 0;
    } else if (n < sizeof(cmdId) - 1) {
      cmdId[n++] = c;
      cmdId[n] = 0;
    }
    return;
  }
  if (c == key[k]) k++; else k = (c == key[0]);
  if (!key[k]) { cap = true; k = 0; n = 0; cmdId[0] = 0; }
}

bool waitFor(const char* token, unsigned long timeout) {
  byte t = 0;
  unsigned long start = millis();
  while (millis() - start < timeout) {
    while (esp.available()) {
      char c = esp.read();
      Serial.write(c);
      listen(c);
      if (c == token[t]) t++; else t = (c == token[0]);
      if (!token[t]) return true;
    }
  }
  return false;
}

// Чесна відправка AT-команди: повертає реальний результат очікування "OK"
bool at(const char* cmd, unsigned long timeout) {
  Serial.print(F("[AT] "));
  Serial.println(cmd);
  esp.println(cmd);
  bool ok = waitFor("OK", timeout);
#if SIM_NO_UART_BRIDGE
  if (!ok) Serial.println(F("[SIM] кадр сформовано, доставку НЕ підтверджено"));
#endif
  return ok;
}

// Чесна відправка даних на канал: без ">" і "SEND OK" повертає false
bool sendOn(byte link, const char* data) {
  Serial.print(F("[AT] AT+CIPSEND="));
  Serial.print(link);
  Serial.print(',');
  Serial.println(strlen(data));
  Serial.println(F("--- PAYLOAD ---"));
  Serial.print(data);
  Serial.println(F("\n---------------"));

  esp.print(F("AT+CIPSEND="));
  esp.print(link);
  esp.print(',');
  esp.println(strlen(data));

  bool ok = false;
  if (waitFor(">", 300)) {
    esp.print(data);
    ok = waitFor("SEND OK", 1000);
  }
#if SIM_NO_UART_BRIDGE
  if (!ok) Serial.println(F("[SIM] кадр сформовано, доставку НЕ підтверджено"));
#endif
  return ok;
}

// Формує JSON за контрактом методички (schema_version, metric, числове value)
bool post(const char* metric, const char* value, const char* unit, const char* source) {
  bool started = at("AT+CIPSTART=4,\"TCP\",\"api.mokxi\",80", 300);

  eventSeq++;
  int bodyLen = snprintf_P(
    body, sizeof(body),
    PSTR("{\"schema_version\":1,\"device_id\":\"%s\",\"event_id\":\"evt-%lu\","
         "\"ts_ms\":%lu,\"metric\":\"%s\",\"value\":%s,\"unit\":\"%s\",\"source\":\"%s\"}"),
    DEVICE_ID, eventSeq, millis(), metric, value, unit, source
  );

  snprintf_P(
    req, sizeof(req),
    PSTR("POST /%s HTTP/1.1\r\nHost: api.mokxi\r\nContent-Type: application/json\r\n"
         "Content-Length: %d\r\nConnection: close\r\n\r\n%s"),
    metric, bodyLen, body
  );

#if SIM_NO_UART_BRIDGE
  emitted = true;
  return sendOn(4, req);
#else
  if (!started) return false;
  return sendOn(4, req) && waitFor("4,CLOSED", 5000);
#endif
}

void updateRule() {
#if !SIM_SCENARIO
  temp = sensor.readCelsius();
#endif
  if (isnan(temp)) {
    Serial.println(F("SENSOR ERROR"));
    deviating = false;
    return;
  }
  float dev = fabs(temp - SETPOINT);
  if (dev > ON_DEV) {
    if (!deviating) { deviating = true; devStart = millis(); }
    if (millis() - devStart >= HOLD) alarmOn = true;
  } else {
    deviating = false;
    if (dev <= OFF_DEV) { alarmOn = false; muted = false; }
  }
}

void handleCommand() {
  cmdReady = false;

  if (!isValidCmdId(cmdId)) {
    Serial.print(F("REJECT invalid command_id: "));
    Serial.println(cmdId);
    return;
  }

  bool duplicate = strcmp(cmdId, lastId) == 0;
  if (!duplicate) {
    muted = true;
    strcpy(lastId, cmdId);
  }
  // Застосовуємо команду до LED перед відправкою ACK
  digitalWrite(LED, alarmOn && !muted);

  snprintf(req, sizeof(req), "ACK %s %s\r\n", cmdId, duplicate ? "duplicate" : "applied");
  Serial.print(req);

  bool ackSent = sendOn(0, req);
#if SIM_NO_UART_BRIDGE
  if (!ackSent) Serial.println(F("[SIM] ACK сформовано, доставку НЕ підтверджено"));
#endif
  at("AT+CIPCLOSE=0", 300);
}

void setup() {
  pinMode(LED, OUTPUT);
  Serial.begin(115200);
  sensor.begin();
  esp.begin(9600);
  delay(2000);

#if SIM_SCENARIO
  temp = SCENARIO[0];
#endif

  at("AT", 300);
  at("AT+CWMODE=1", 300);
  at("AT+CWJAP=\"Mokxi-Lab\",\"breadboard\"", 300);
  at("AT+CIPMUX=1", 300);
  at("AT+CIPSERVER=1,80", 300);
}

void loop() {
  while (esp.available()) {
    char c = esp.read();
    Serial.write(c);
    listen(c);
  }

#if SIM_NO_UART_BRIDGE
  while (Serial.available()) {
    char c = Serial.read();
    listen(c);
  }
#endif

  if (cmdReady) handleCommand();

  if (millis() - lastRead >= 500) {
    lastRead = millis();
    updateRule();
  }
  digitalWrite(LED, alarmOn && !muted);

  if (alarmOn != reported && millis() - lastAlarmTry >= RETRY_EVERY) {
    lastAlarmTry = millis();
    if (post("alarm", alarmOn ? "1" : "0", "state", "alarm_rule")) {
      reported = alarmOn;
    }
  }

#if SIM_SCENARIO
  if (scenIdx < SCENARIO_LEN && millis() - lastSend >= SEND_EVERY) {
    lastSend = millis();
    temp = SCENARIO[scenIdx++];
    updateRule();
    char value[12];
    dtostrf(temp, 1, 2, value);
    Serial.print(F("\n[SIM "));
    Serial.print(scenIdx);
    Serial.print('/');
    Serial.print(SCENARIO_LEN);
    Serial.print(F("] Temperature: "));
    Serial.println(value);
    post("temperature", value, "C", "simulated");
    if (scenIdx == SCENARIO_LEN) {
      Serial.println(F("\n[SIM] Сценарій з 33 подій завершено."));
    }
  }
#else
  if (millis() - lastSend >= SEND_EVERY && !isnan(temp)) {
    lastSend = millis();
    char value[12];
    dtostrf(temp, 1, 2, value);
    Serial.print(F("\nTemperature: "));
    Serial.println(value);
    post("temperature", value, "C", "MAX31855K");
  }
#endif
}