# 记忆地图 · 关系图与资源图

单人记忆/资产关系图（旧称资产地图）：节点越大关系越多，分组气泡、到期提醒条、影响分析、模糊搜索。
带事实层字段（来源、置信度、状态、有效期）、三层视图、智能召回、context-pack 上下文包导出和受控提议待审核；私密信息只存 okey:// 引用，不存密钥原文。
维护归机器人（任何 AI 读 `/api/help` 即可维护），人只看和搜索，手动编辑保留。

## 部署

```bash
mkdir -p data
docker compose up -d
# 打开 http://127.0.0.1:8092/
```

默认只绑定本机 127.0.0.1。从局域网/尾网访问时，把 compose 的端口绑定改成
你的局域网/尾网 IP（如 `192.168.1.10:8092:8092`，换成你自己的），并在
`ALLOWED_HOSTS` 里加上同样的 IP（逗号分隔），否则 Host 白名单会返回
403（防 DNS 重绑定）。

无鉴权设计：只在内网/尾网使用，不要部署到公网，不要套隧道开放公网访问。

## 接口（机器人维护）

- `GET /api/help` — 纯文本维护说明（先读这个）
- `GET /api/data` — 全部数据 JSON，带 ETag
- `PUT /api/data` — 整包写入，需 `If-Match` + `X-Asset-Map: 1`
- `GET /api/export.txt` — 给 AI 读的纯文本版
- `GET /api/expiring?days=30` — 快到期清单
- `GET /api/changelog` — 变更记录
- `GET /health` — 健康检查

数据文件在 `./data/data.json`，备份就是复制这个文件（连同 `changelog.jsonl`）。

写入带乐观锁（ETag/If-Match）：机器人改数据不会覆盖你拖动的位置，
离线编辑重连时不会被服务端数据静默覆盖，恢复/导入的数据会做完整校验。
`seed.example.json` 是示例数据格式。

## 许可

PolyForm Noncommercial 1.0.0（不允许商用，见 LICENSE）。
