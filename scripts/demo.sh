#!/usr/bin/env bash
# 端到端演示：录入设置 -> 提交电子卡发证 -> 查有效范围 -> 更正启用时刻（越界退回/范围内生效）
# 用法：先启动服务（docker compose up 或 uvicorn app.main:app），再执行 scripts/demo.sh
set -u
BASE="${BASE_URL:-http://localhost:8000}"

req() { # req <方法> <路径> [JSON]
  local method="$1" path="$2" body="${3:-}"
  echo "==> $method $path"
  if [ -n "$body" ]; then
    curl -sS -X "$method" "$BASE$path" -H 'Content-Type: application/json' -d "$body" -w '\nHTTP %{http_code}\n\n'
  else
    curl -sS -X "$method" "$BASE$path" -w '\nHTTP %{http_code}\n\n'
  fi
}

echo "### 1. 赛务录入：分岔点 100，原线 [101,102]，绕行线 [111,112,111]，启用时刻 36000"
req PUT /api/settings '{"fork_point":100,"original_route":[101,102],"detour_route":[111,112,111],"activation_time":36000}'

echo "### 2. 终点提交电子卡：A001 过岔 35000（未到启用时刻，走原线，多打 999 跳过）-> 发证"
req POST /api/cards '{"card_number":"A001","records":[{"point":100,"time":35000},{"point":101,"time":35100},{"point":999,"time":35150},{"point":102,"time":35200}]}'

echo "### 3. A001 原卡重试 -> 返回原证"
req POST /api/cards '{"card_number":"A001","records":[{"point":100,"time":35000},{"point":101,"time":35100},{"point":999,"time":35150},{"point":102,"time":35200}]}'

echo "### 4. A001 同号换卡 -> 退回"
req POST /api/cards '{"card_number":"A001","records":[{"point":100,"time":35000},{"point":101,"time":35101},{"point":102,"time":35200}]}'

echo "### 5. B001 过岔 37000（已到启用时刻，走绕行线，111 分次打卡）-> 发证"
req POST /api/cards '{"card_number":"B001","records":[{"point":100,"time":37000},{"point":111,"time":37100},{"point":112,"time":37200},{"point":111,"time":37300}]}'

echo "### 6. C001 过岔 37000 却走原线 -> 不合格不发证"
req POST /api/cards '{"card_number":"C001","records":[{"point":100,"time":37000},{"point":101,"time":37100},{"point":102,"time":37200}]}'

echo "### 7. 查询：让全部完赛证继续有效的启用时刻范围（含限制上下界的证号）"
req GET /api/settings/activation-time/valid-range

echo "### 8. 更正到 35000（越下界，会让 CERT-0001 失效）-> 退回，继续用原时刻"
req POST /api/settings/activation-time '{"activation_time":35000}'

echo "### 9. 更正到 37000（范围内）-> 生效"
req POST /api/settings/activation-time '{"activation_time":37000}'

echo "### 10. 更正后 D001 过岔 36500 < 37000，按原线验 -> 发证（发证以生效时状态为准）"
req POST /api/cards '{"card_number":"D001","records":[{"point":100,"time":36500},{"point":101,"time":36600},{"point":102,"time":36700}]}'

echo "### 11. 全部完赛证"
req GET /api/certificates
