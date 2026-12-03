#!/bin/bash
# MAGI 허브 실행 — Finder에서 더블클릭하면 터미널이 열리고 허브가 켜진다.
# 끄려면 이 터미널 창에서 Ctrl+C 또는 창을 닫는다.
cd "$(dirname "$0")" || exit 1


PORT=$(python3 -c 'import json,os
c=json.load(open("config.json"))
if os.path.exists("config.local.json"): c.update(json.load(open("config.local.json")))
print(c.get("port",8765))' 2>/dev/null)
PORT=${PORT:-8765}

# 이미 켜져 있는 허브가 있으면 끄고 새로 켠다
OLD=$(lsof -ti tcp:"$PORT" -sTCP:LISTEN 2>/dev/null)
if [ -n "$OLD" ]; then
  echo "이미 켜져 있던 허브를 끄고 다시 시작합니다."
  kill $OLD 2>/dev/null
  # 허브는 끄기 전에 진행 중인 AI 작업을 멈추고 저장하므로 몇 초 걸릴 수 있다. 포트가 비워질 때까지 기다린다.
  for i in $(seq 1 60); do
    lsof -ti tcp:"$PORT" -sTCP:LISTEN >/dev/null 2>&1 || break
    sleep 0.5
  done
  if lsof -ti tcp:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "기존 허브가 30초 안에 꺼지지 않았습니다. 터미널을 확인한 뒤 다시 실행하세요."
    exit 1
  fi
fi

# 허브가 뜨면 브라우저를 연다
( for i in $(seq 1 20); do
    sleep 0.5
    if curl -s -o /dev/null "http://127.0.0.1:$PORT/"; then open "http://127.0.0.1:$PORT/"; break; fi
  done ) &

python3 server/magi.py
code=$?
if [ $code -ne 0 ]; then
  echo
  echo "MAGI 허브가 오류로 꺼졌습니다 (종료 코드 $code). 위 내용을 복사해 알려 주세요."
  read -r -p "엔터를 누르면 창을 닫습니다." _
fi
