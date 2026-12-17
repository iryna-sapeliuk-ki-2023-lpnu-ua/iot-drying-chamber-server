#include <ESP8266WiFi.h>
#include <WiFiClient.h>
#include <WiFiServer.h>

WiFiServer server(80);
WiFiClient clientIn;   // канал 0 (вхідний запит GET /mute/<id>)
WiFiClient clientOut;  // канал 4 (вихідний POST на api.mokxi)

void setup() {
  Serial.begin(9600);
  Serial.setTimeout(500);
  WiFi.begin("Mokxi-Lab", "breadboard");

  unsigned long start = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - start < 10000) delay(200);
  Serial.println("READY");
}

void sendData(int link, unsigned int len) {
  Serial.println(">");

  String req;
  req.reserve(len);
  unsigned long start = millis();
  while (req.length() < len && millis() - start < 5000) {
    if (Serial.available()) req += (char)Serial.read();
    else delay(1);
  }

  if (req.length() != len) {
    Serial.println("ERROR");
    return;
  }

  if (link == 4 && clientOut.connected()) {
    clientOut.print(req);
    Serial.println("SEND OK");
    start = millis();
    while ((clientOut.connected() || clientOut.available()) && millis() - start < 5000) {
      if (clientOut.available()) Serial.write(clientOut.read());
      else delay(1);
    }
    clientOut.stop();
    Serial.println("\r\n4,CLOSED");
  } else if (link == 0 && clientIn.connected()) {
    clientIn.print(req);
    Serial.println("SEND OK");
  } else {
    Serial.println("ERROR");
  }
}

void handleIncomingServer() {
  if (!clientIn || !clientIn.connected()) {
    WiFiClient newClient = server.available();
    if (newClient) {
      clientIn = newClient;
    }
  }
  if (clientIn && clientIn.available()) {
    while (clientIn.available()) {
      Serial.write(clientIn.read()); // передає GET /mute/<id> на Uno
    }
  }
}

void loop() {
  handleIncomingServer();

  if (!Serial.available()) return;

  String line = Serial.readStringUntil('\n');
  line.trim();
  if (line.length() == 0) return;

  if (line.startsWith("AT+CIPSTART=")) {
    // Очікуємо: AT+CIPSTART=4,"TCP","api.mokxi",80
    clientOut.stop();
    if (clientOut.connect("api.mokxi", 80)) {
      Serial.println("4,CONNECT\r\nOK");
    } else {
      Serial.println("ERROR");
    }
  } else if (line.startsWith("AT+CIPSEND=")) {
    // Парсимо формат <link>,<len> (наприклад, 4,120 або 0,15)
    int comma = line.indexOf(',');
    if (comma > 0) {
      int link = line.substring(11, comma).toInt();
      unsigned int len = line.substring(comma + 1).toInt();
      sendData(link, len);
    } else {
      sendData(4, line.substring(11).toInt());
    }
  } else if (line.startsWith("AT+CIPSERVER=1,80")) {
    server.begin();
    Serial.println("OK");
  } else if (line.startsWith("AT+CIPCLOSE=0")) {
    clientIn.stop();
    Serial.println("0,CLOSED\r\nOK");
  } else if (line.startsWith("AT+CIPCLOSE")) {
    clientOut.stop();
    Serial.println("4,CLOSED\r\nOK");
  } else if (line.startsWith("AT")) {
    Serial.println("OK");
  }
}