import json
import os
import re
import time
from datetime import datetime, timezone

import requests

SERVER_URL = os.getenv(
    "SERVER_URL", "https://iot-drying-chamber-server.onrender.com"
)
LOG_FILE = os.getenv("LOG_FILE", "log.txt")

AIO_USERNAME = os.getenv("AIO_USERNAME", "")
AIO_KEY = os.getenv("AIO_KEY", "")
AIO_ENABLED = bool(AIO_USERNAME and AIO_KEY)


def send_to_adafruit(metric: str, value) -> None:
  if not AIO_ENABLED:
    return
  feed = "temperature" if metric == "temperature" else "alarm"
  url = f"https://io.adafruit.com/api/v2/{AIO_USERNAME}/feeds/{feed}/data"
  headers = {"X-AIO-Key": AIO_KEY}
  try:
    r = requests.post(url, headers=headers, json={"value": value}, timeout=5)
    if r.status_code not in (200, 201):
      print(f"  [AIO] Помилка {feed}: {r.status_code} {r.text}")
    else:
      print(f"  [AIO] -> {feed}={value} OK")
  except Exception as e:
    print(f"  [AIO] Збій підключення: {e}")


def send_acks(text: str) -> None:
  matches = re.findall(r"ACK\s+([A-Za-z0-9_-]+)\s+(applied|duplicate)", text)
  unique_cmd_ids = list(dict.fromkeys(cmd_id for cmd_id, _ in matches))

  if not unique_cmd_ids:
    print("ACK у лозі не знайдено.")
    return

  print(f"\nЗнайдено унікальних ACK у лозі: {len(unique_cmd_ids)}")
  for cmd_id in unique_cmd_ids:
    try:
      r = requests.post(f"{SERVER_URL}/api/commands/{cmd_id}/ack", timeout=5)
      print(f"  [ACK] {cmd_id} -> {r.status_code} {r.json()}")
    except Exception as e:
      print(f"  [ACK] Помилка відправки {cmd_id}: {e}")


def main():
  with open(LOG_FILE, "r", encoding="utf-8") as f:
    text = f.read()

  payloads = re.findall(r'\{[^{}]*"schema_version"[^{}]*\}', text)
  print(f"Знайдено подій у лозі Mokxi: {len(payloads)}")

  for raw in payloads:
    data = json.loads(raw)
    data["observed_at"] = (
        datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )
    endpoint = "/temperature" if data["metric"] == "temperature" else "/alarm"

    try:
      r = requests.post(f"{SERVER_URL}{endpoint}", json=data, timeout=5)
      resp = r.json()
      print(
          f"{data['event_id']} ({data['metric']}={data['value']}) ->"
          f" {r.status_code} {resp}"
      )

      if r.status_code == 200:
        send_to_adafruit(data["metric"], data["value"])
        time.sleep(0.5)
    except Exception as e:
      print(f"Помилка відправки {data['event_id']}: {e}")

  send_acks(text)


if __name__ == "__main__":
  main()
