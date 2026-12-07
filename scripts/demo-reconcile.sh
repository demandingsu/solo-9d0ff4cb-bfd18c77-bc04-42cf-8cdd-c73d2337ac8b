#!/usr/bin/env bash
# 赛前布点核对端到端演示：
#   1) 录入布点（分岔点 + 原线 + 绕行线，合计 <=9 个不同点位）
#   2) 原线/绕行线各交一张试走卡 -> 同一套布点求解 -> 逐点列出设备编号支持集与“一定装错”
#   3) 补报冲突 / 与卡片矛盾的补报 -> 409 退回并保留原核对；更正补报被采纳
#   4) 改线 -> 当前轮停用、补报被拒 -> 重新试走自动开新一轮
#   5) 两卡各自对得上却无法共用布点 -> 409 no_shared_layout（各自可解诊断）
#   6) 新一轮用一致的两卡重新核对出结论
# 用法：先启动服务（docker compose up --build 或 uvicorn app.main:app --port 8000），
#       再执行 bash scripts/demo-reconcile.sh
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

echo "########## 0. 交互式文档：$BASE/docs （Swagger UI 可直接试全部布点核对接口） ##########"
curl -sS -o /dev/null -w 'GET /docs -> HTTP %{http_code}\n' "$BASE/docs"
echo

echo "########## 1. 赛务录入布点：分岔 100；原线 [101,102]；绕行 [111,112,111]（5 个不同点位） ##########"
req PUT /api/settings '{"fork_point":100,"original_route":[101,102],"detour_route":[111,112,111],"activation_time":36000}'

echo "########## 2. 交两张试走卡（真实布点：点位 101/102 的设备互换；原线卡多打一笔 888 可跳过） ##########"
echo "--- 原线卡按卡内顺序读到：100,102,888(多打),101；绕行线卡：100,111,112,111（111 分次打卡） ---"
req POST /api/reconciliation/trial-walk '{"original":{"card_number":"TRIAL-O-01","records":[{"point":100,"time":1000},{"point":102,"time":1010},{"point":888,"time":1015},{"point":101,"time":1020}]},"detour":{"card_number":"TRIAL-D-01","records":[{"point":100,"time":1000},{"point":111,"time":1010},{"point":112,"time":1020},{"point":111,"time":1030}]}}'

echo "########## 3. 查看核对总览：逐点支持的设备编号；101/102 的点号不在支持集中 -> 一定装错 ##########"
req GET /api/reconciliation

echo "########## 4. 补报冲突（一）：现场抄号声称点位 101 装的是 101，与两卡推导出的 102 矛盾 -> 409 退回，保留原核对 ##########"
req POST /api/reconciliation/reports '{"point":101,"device_number":101,"reporter":"巡检甲"}'

echo "########## 5. 补报冲突（二）：先采纳 点位111->111，再补 点位111->112（同点两抄号）-> 409 report_conflict，后一条留 rejected ##########"
req POST /api/reconciliation/reports '{"point":111,"device_number":111,"reporter":"巡检乙"}'
req POST /api/reconciliation/reports '{"point":111,"device_number":112,"reporter":"巡检丙"}'

echo "########## 6. 更正补报：点位 101 现场抄号 102（与卡片一致）-> 201 采纳并计入本轮核对 ##########"
req POST /api/reconciliation/reports '{"point":101,"device_number":102,"reporter":"巡检甲复核"}'

echo "########## 7. 改线：赛务把原线改为 [101,102,103]、绕行改为 [101,111,112] -> 当前轮停用 ##########"
req PUT /api/settings '{"fork_point":100,"original_route":[101,102,103],"detour_route":[101,111,112],"activation_time":36000}'

echo "########## 8. 停用期间查总览（state=suspended），补报被拒 ##########"
req GET /api/reconciliation
req POST /api/reconciliation/reports '{"point":101,"device_number":101}'

echo "########## 9. 必测场景：新布局下两张卡各自单独都能解释，却要求不同的 π(101)，无法共用布点 -> 409 no_shared_layout ##########"
echo "--- 原线卡 [100,101,102,103] 要求 π(101)=101；绕行卡 [100,102,111,112] 要求 π(101)=102 ---"
req POST /api/reconciliation/trial-walk '{"original":{"records":[{"point":100},{"point":101},{"point":102},{"point":103}]},"detour":{"records":[{"point":100},{"point":102},{"point":111},{"point":112}]}}'

echo "########## 10. 重新试走：用同一套恒等布点的两卡覆盖提交（自动开第 2 轮）-> 200 出结论 ##########"
req POST /api/reconciliation/trial-walk '{"original":{"records":[{"point":100},{"point":101},{"point":102},{"point":103}]},"detour":{"records":[{"point":100},{"point":101},{"point":111},{"point":112}]}}'

echo "########## 11. 轮次留档：第 1 轮 suspended（改线停用），第 2 轮 open（当前受理轮） ##########"
req GET /api/reconciliation/rounds

echo "########## 12. 别名短路径也可用：GET /api/layout-check ##########"
req GET /api/layout-check

echo "演示完成。完整接口见 $BASE/docs ；自测见 tests/test_reconciliation.py（17 个用例）。"
