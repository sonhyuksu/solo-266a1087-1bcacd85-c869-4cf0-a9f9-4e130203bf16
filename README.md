# 地图服务双 PVC 快照演练台（Flask + Docker Compose）

地图服务的**瓦片**与**索引**分别存放在两个 Kubernetes PVC 上。本项目用 Flask
实现一个本地快照演练页：可以发布新版地图、为两个卷分别设置快照耗时与成败、
设置停写上限并发起双卷快照；对已完成的快照组执行“试读”时，只从该组自己的
副本读取索引和瓦片，且二者必须同时对应**快照发起时最后一次完成的发布**。
停写到达上限必须强制恢复写入；若届时版本尚未固定，或任一卷快照失败，
该组不可试读，旧快照组照常可用。页面展示停写时长与中间副本峰值字节数。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 打开 http://localhost:8000
docker compose logs -f          # 查看日志
docker compose down             # 停止（保留命名卷数据）
docker compose down -v          # 停止并删除三个演练卷（清空数据）
```

Compose 把三个命名卷挂进容器，前两个分别模拟题目中的两块 PVC：

| Compose 卷 | 容器内路径 | 对应 Kubernetes PVC | 内容 |
| --- | --- | --- | --- |
| `map-tiles-pvc` | `/data/pvc-tiles` | `map-tiles-pvc` | 瓦片 PNG（按版本不可变目录） |
| `map-index-pvc` | `/data/pvc-index` | `map-index-pvc` | 索引清单 `index.json` + current 指针 |
| `map-drill-state` | `/data/state` | （演练状态卷） | 台账 `drill.json`、`snapshots/<组>/` 正式组副本、`staging/` 中间副本 |

> 生产 K8s 拓扑参考见 [`deploy/k8s.yaml`](deploy/k8s.yaml)（两个 PVC + 挂载它们的
> Deployment + Service）。本演练不依赖真实集群。

无 Docker 时的本地运行：

```bash
./run_local.sh                 # 自动建 .venv 并安装 requirements.txt，Waitress 监听 :8000
# 或手动：
python3 -m pip install -r requirements.txt
python3 -m app.server          # Flask 自带服务器，监听 0.0.0.0:8000
```

## 2. 页面操作与三个必测场景

页面为单页控制台（中文，原生 JS，无外部 CDN 依赖），每秒轮询 `/api/state`。

1. **发布新版地图**：点“发布新版本”。每版生成 85 张合法 PNG 瓦片
   （z=0..3，`2^z × 2^z` 张，64×64，颜色/图案随版本变化）和一份带
   每张瓦片 `size + sha256` 的索引清单；两个卷先写不可变的
   `versions/vXXXX/`，再原子切换 `current.json`，最后写入发布台账——
   台账提交后该发布才计为“完成”。
2. **正常双卷快照 + 试读**：在“发起双卷快照”卡片设置两卷的快照耗时
   （秒）与“失败”勾选、停写上限、版本固定模拟耗时，点击发起。
   快照组列表出现 `G0001…`；完成后点该行“试读”（或在左下下拉选择后点
   “试读选中组”）。试读面板给出校验清单、组副本/在线卷两套 85 张瓦片
   马赛克对照、索引摘要、停写时长与组副本字节。
3. **交错发布**：把“版本固定模拟耗时”调到 ≥1s、两卷快照耗时调到 2s 左右，
   发起后立刻点发布——停写窗口内会收到 409 并被计数；版本固定、写入恢复后
   （卷快照仍在后台复制）再发布新版，在线卷前进，而快照组试读仍锁定发起时
   的版本，哈希逐一比对一致。
4. **停写到期**：把“停写上限”设为 `1s`、“版本固定模拟耗时”设为 `2.5s`
   （即上限先于固定步骤到达）。顶部状态徽章会在约 1s 时从“停写中”变为
   “上次停写到点恢复”；之后发布立即成功；该组最终标记
   `version_not_pinned_by_deadline`，试读返回 409；此前的旧组仍可试读。
5. **单卷失败**：勾选其中一卷（如索引卷）“失败”，另一卷保持成功。
   组最终为 `failed / volume_snapshot_failed`，失败卷显示注入失败，成功卷
   显示复制字节；该组试读被拒，旧组不受影响。

页面顶部与组行还展示：每组停写时长（到点强制结束的组带“到点”标记）、
全局**中间副本峰值字节**与当前中间副本字节（`staging/` 计量）、
每组可展开的事件日志和校验 JSON。

页面新增“🩺 就绪探针核验”卡片：显示 `/api/ready` 的 200/503 状态、受检版本、
核验龄、最近轮次与核验耗时、两卷指针实际版本、索引 / 瓦片摘要比对结果、
探针统计；值班员可在此设置**下一轮核验**的延时（慢盘）或瓦片读取故障，
查看受检版本与未就绪原因。顶部徽章同时显示存活与就绪状态。

## 3. 实现要点

```
app/
  config.py    路径/参数（环境变量覆盖，Compose 注入 PVC 挂载路径）
  storage.py   卷布局、PNG 生成、原子写、整卷复制到 staging、ByteMeter、
               组副本哈希校验、试读路径安全解析（正则 + resolve 防穿越）
  engine.py    DrillEngine：发布台账、全局停写会话 + threading.Timer 截止、
               快照组状态机、双卷并行任务、失败判定、JSON 持久化、试读聚合
  readiness.py 就绪核验：以最后完成发布为受检版本，核验两卷 current 指针、
               索引摘要与每张瓦片摘要；后台轮次 + 同版共享 + 200ms 探针预算、
               8 秒有效期、一次性慢盘/读故障注入
  server.py    Flask 路由 / API / 错误码 / 页面与文件服务（/api/health 存活、
               /api/ready 就绪）
  templates/index.html, static/app.js, static/styles.css
scripts/selftest.py      端到端自测（可自启临时服务，也可 --base-url 打 Compose）
scripts/readiness_test.py 就绪探针专项自测（慢盘 / 换版 / 读故障恢复）
deploy/k8s.yaml      真实双 PVC 拓扑参考（含 readinessProbe 与 livenessProbe）
Dockerfile / docker-compose.yml / requirements.txt
```

### 时序与一致性设计

- **版本固定点在发起请求内同步完成捕获**：`POST /api/groups` 在请求线程中
  建组、把 `target_version` 记为发布台账最后一条完成记录、打开全局停写会话并
  启动截止定时器，然后才启动后台编排线程。因此响应返回后任何发布都被拒。
- **停写窗口只覆盖“固定所需版本”的临界区**：后台线程执行可配置的固定模拟
  耗时；固定提交与结束停写在同一把状态锁内完成（与截止定时器互斥，形成
  线性化竞争：谁先拿到锁谁生效）。固定成功即取消定时器、恢复写入并记录真实
  停写时长；若截止定时器先触发，则强制恢复写入、置 `expired`，编排线程醒来
  后把组判为 `version_not_pinned_by_deadline`。
- **为什么写入恢复后仍能拷出一致副本**：发布是“不可变版本目录 + 原子
  `current.json` 指针”的追加式布局，固定版本的目录在发布完成后永不修改；
  快照复制的是整个卷，即使复制期间有新发布追加，也不会破坏固定版本树。
  试读不依赖组副本里的 `current`，而是严格按组记录的 `pinned_version` 从
  `snapshots/<gid>/<vol>/versions/<pinned>/` 读取，并用发布台账中的
  索引哈希与每张瓦片的 `size/sha256` 做全量校验。
- **快照副本流程**：卷 → `staging/<gid>/<vol>/`（逐文件原子落盘、
  `ByteMeter` 按字节计数并维护峰值）→ 同文件系统 `os.replace` 提升为
  `snapshots/<gid>/<vol>/`；失败或异常时清理 staging 并释放计量前缀。
  中间副本峰值是进程内计量的历史最大值（并把峰值基线持久化到
  `state/drill.json`）。
- **失败语义**：固定超时、任一卷注入失败/复制异常、组副本校验不过，
  组一律 `failed + readable=false`；试读与组文件路由对不可读组返回 409。
  已 `completed` 的组记录与副本不被任何后续组影响。
- **并发**：发布用 `write_lock` 串行化；停写为全局单会话（固定阶段极短，
  重叠发起返回 409 `stop_already_active`）；每组两个卷任务并行，多组可并行
  复制，字节计量线程安全。状态变更经 `RLock` 并原子写 JSON。

### 就绪探针（`/api/ready`，Kubernetes readiness）

进程存活由 `/api/health` 报告（不做任何卷校验，能响应即 200），K8s
`livenessProbe` 用它；就绪由 `/api/ready` 报告，K8s `readinessProbe` 用它：

- **受检版本**：每次核验都取发布台账**最后一次完成的发布**。发布进行中
  （两个 `current.json` 正在切换）探针直接 503；发布台账提交完成后立即
  作废旧版结果并启动新版核验，之后的探针只认新版。
- **核验内容**：瓦片卷与索引卷的 `current.json` 必须都指向受检版本；索引
  文件 SHA256 必须等于台账记录；索引清单版本 / 瓦片数与台账一致；逐张
  瓦片读取并比对大小 + SHA256。
- **通过条件**：核验通过且距**核验完成**未满 8 秒（`FRESH_WINDOW_S`）。
  超过 8 秒后结果作废，下一次探针会触发新一轮核验，等待预算内完成才 200。
- **并发共享 + 200ms 预算**：同一受检版本的并发探针只共用一轮核验；每个
  HTTP 探针最多在条件变量上等 200ms（`PROBE_WAIT_S`），到时仍无有效通过
  结果即 503，不占用请求线程执行慢核验（核验在后台线程跑）。
- **值班员注入**：页面“就绪探针核验”卡片可设置**下一轮**核验延时（模拟
  慢盘）或瓦片读取故障；注入被下一轮消费后立即清空，失败轮次结束后后续探针
  自动触发新一轮并恢复。页面同时展示受检版本、最近轮次、未通过原因、
  两卷指针实际版本、探针统计。

### HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/health` | 存活检查：只确认进程可响应，不做卷核验（K8s livenessProbe） |
| `GET` | `/api/ready` | 就绪检查：当前发布核验通过且未满 8 秒才 200，否则 503（K8s readinessProbe） |
| `POST` | `/api/readiness/injection` | 为**下一轮**核验设置延时 / 瓦片读取故障；`{"delay_ms":1200,"tile_read_fault":true}`，`{"clear":true}` 清除 |
| `POST` | `/api/readiness/verify` | 运维手动触发一轮核验并等待结果（`{"wait_ms":800}`） |
| `GET` | `/api/readiness` | 核验状态：受检版本、最近轮次、未通过原因、注入、探针统计 |
| `GET` | `/api/state` | 全量状态：卷指针、发布台账、组列表、事件、停写会话、就绪核验、字节统计 |
| `POST` | `/api/publish` | 发布新版；body `{"slow_ms":0}`；停写中 409 |
| `POST` | `/api/settings` | 更新默认停写上限 / 固定延迟 |
| `POST` | `/api/groups` | 发起双卷快照；body 见下 |
| `GET` | `/api/groups/<id>` | 组详情（事件、卷结果、停写指标、校验） |
| `GET` | `/api/groups/<id>/trial-read` | 试读聚合（索引清单 + 瓦片清单 + 校验）；不可读 409 |
| `GET` | `/api/groups/<id>/index` | 仅返回该组副本的固定版 `index.json` |
| `GET` | `/api/groups/<id>/tiles/<z>/<x>/<y>.png` | 仅返回该组固定版本树内的瓦片（路径白名单 + 防穿越） |
| `GET` | `/api/live/index`、`/api/live/tiles/...` | 在线地图服务：始终读两个卷的当前发布 |

发起快照的 body 示例：

```json
{
  "stop_limit_s": 8,
  "pin_delay_s": 0.2,
  "volumes": {
    "tiles": { "duration_s": 1.0, "fail": false },
    "index": { "duration_s": 1.0, "fail": false }
  }
}
```

## 4. 自动化自测与实测结果

```bash
python3 scripts/selftest.py                 # 自动起临时服务 + 临时数据目录，跑完即清理
python3 scripts/selftest.py --base-url http://localhost:8000   # 打 Compose 起的服务
```

`scripts/selftest.py` 用真实 HTTP 覆盖 54 项断言，输出逐项 PASS/FAIL，
并写 `selftest-report.json`。本次交付前在沙箱内实测结果：

- **结果：54/54 全部 PASS**（Flask 3.1.3 / Python 3.11，另用 Dockerfile
  同款 Waitress 入口做过冒烟：发布 85 瓦片 → 快照 G0001 completed →
  试读校验通过 → 组瓦片路由返回合法 PNG）。
- 场景与关键实测数据（报告中的一次运行，6 个发布版本、4 个快照组）：

| 场景 | 组 | 配置 | 实测 |
| --- | --- | --- | --- |
| 正常基线 + 试读 | G0001 | pin 0.1s，两卷各 0.4s | `completed`，固定 `v0002`，停写 **102.4 ms**，校验全过，瓦片 SHA256 与台账一致；端到端 0.93s |
| 交错发布 | G0002 | pin 1.2s，两卷各 2.0s，上限 10s | 停写中发布 **409**（拦截计数 1）；pin 后发布 V4 与 2s 后台拷贝交错；组固定 **`v0003`**，停写 **1203.4 ms**（无到点）；组内瓦片哈希=V3，在线已是 V4 且同路径瓦片哈希不同；端到端 4.02s |
| 停写到期 / 版本未固定 | G0003 | 上限 **1.0s**，pin **2.5s** | 截止定时器客户端观测 **1.04s** 强制恢复；到点后发布 V6 成功；组失败 `version_not_pinned_by_deadline`，停写记录 **1000.3 ms**（capped），试读 409；端到端 2.51s |
| 单卷失败 | G0004 | 瓦片 0.6s 成功，索引 0.6s 注入失败 | 组失败 `volume_snapshot_failed`；索引卷 `ok=false/injected=true`，瓦片卷 `ok=true`；试读 409；端到端 1.85s |
| 旧组可用 | G0001/G0002 | — | G0003、G0004 失败后，G0001（v0002）与 G0002（v0003）试读均 200 且版本不变 |
| 计量 / 安全 | — | — | 中间副本**峰值 156,094 字节**，结束后当前中间副本归 0；`../` 穿越返回 4xx；合法组瓦片返回 `image/png` 且 PNG 魔数正确；不存在组 404 |

其余核对：`python3 -m compileall app` 通过；`node --check app/static/app.js`
通过；`docker-compose.yml` 经 YAML 解析（1 个服务、3 个卷、3 个挂载）与
Dockerfile 关键指令静态核对通过。

### 就绪探针专项实测（`scripts/readiness_test.py`）

```bash
python3 scripts/readiness_test.py                              # 自启 Waitress 临时服务
python3 scripts/readiness_test.py --base-url http://localhost:8000  # 打 Compose
```

用真实 HTTP（Waitress 12 线程）覆盖 39 项断言，写 `readiness-report.json`。
本次运行 **39/39 PASS**，关键实测：

| 场景 | 配置 / 操作 | 实测 |
| --- | --- | --- |
| 基线 | 无发布 → 发布 v0001 | 无发布 503 `no_completed_publish`；`/api/health` 始终 200；发布后首次探针 **200**（5.6ms，核验已由发布完成事件启动），受检版本 v0001，核验龄 < 8s |
| 慢盘 | 注入 `delay_ms=1200`，等有效期 8.11s 过期后 8 个并发探针 | 8 个全部 **503 `verification_pending`**，单探针耗时 **202.6–205.9ms**（200ms 等待预算 + 网络），全部共用 **轮次 #2**；注入被该轮消费并清空；1.2s 后探针恢复 200 |
| 核验中换版 | 慢轮进行中发布 v0002 | 发布成功；v0001 的旧轮结束后探针 200 的 `verified_version` 仍是 **v0002**，且来自 v0002 自己的轮次；受检版本立即切到 v0002 |
| 瓦片读故障 | 注入 `tile_read_fault` | 故障轮失败 `tile_read_fault`，差异明细为 `2/1/1.png: injected_read_fault`；该轮结束后首探针 503 `verification_failed` 并带原因；下一条探针触发无注入的新轮，**自动恢复 200** |
| 指针不一致 | 人为把索引卷 current 改回 v0001 | 探针 503；原因 `current_pointer_mismatch`，记录两卷实际指针（瓦片 v0002 / 索引 v0001）；指针修复后恢复 200 |
| 统计 | — | 本轮 22 次探针：200 5 次 / 503 17 次、共用轮次 14 次、核验轮 8 次（5 通过 / 3 失败）；`/api/health` 在未就绪期间仍 200 |

另外做了 4 线程并发探针 × 10 次连续发布的冒烟：240 次探针无异常，所有 200
结果的 `verified_version` 与 `inspected_version` 一致。

## 5. 已知边界 / 未完成项（如实说明）

1. **本沙箱没有 Docker 守护进程（`docker` 命令不存在）、无 root/sudo 且禁止
   用户命名空间**，因此未能在交付环境里真正执行 `docker compose up --build`；
   Compose 文件、K8s 清单已做 YAML 解析与结构断言，应用已用 Dockerfile 中
   同一 WSGI 入口（`python -m waitress app.server:app`）在本机实测通过。
   在有 Docker 的机器上 `docker compose up --build` 即可复现全部自测（也可再跑
   `python3 scripts/selftest.py --base-url http://localhost:8000` 与
   `python3 scripts/readiness_test.py --base-url http://localhost:8000`）。
2. 就绪核验是**应用进程内的轮次调度**：同版并发探针共用一轮依赖单进程
   （与当前单副本演练、单进程 JSON 状态一致）。多副本部署时每个 Pod 各自
   核验、各自返回结果；若要多 Pod 共享一轮核验需另加协调层（未实现）。
3. 核验直接以“最后一次完成的发布”为准，不读组副本；发布进行中（`publish_started`
   到 `publish_completed`）探针一律 503，属于有意的保守语义。若进程在发布
   中途崩溃，卷上可能留下半写版本目录，但 `current.json` 原子切换保证指针
   只会指向完整版本；重启后探针会按台账重新核验并如实返回 503。
4. “慢盘 / 读故障”是页面可控的**注入模拟**（延时 sleep 与指定瓦片读取失败），
   不是真实磁盘故障注入；真实慢盘由核验耗时体现，但不会让 `/api/ready`
   超过 200ms 预算（超预算一律 503）。
5. 快照是**本地目录复制的演练模型**（staging 中间副本 → rename 组副本），
   没有对接真实 Kubernetes CSI `VolumeSnapshot` / 快照控制器；“快照耗时”
   与“成败”是页面可注入的模拟参数，用于编排演练与故障演示。
6. 停写是**应用级屏障**（HTTP 发布返回 409 + 引擎状态位 + 截止定时器），
   不是存储卷级 freeze；真实环境中应配合快照前的文件系统 freeze / CSI
   一致性快照。
7. 状态持久化为单进程 JSON（`state/drill.json`），按单副本演练设计；
   进程重启后仍在 running 的组会被标记 `interrupted_by_restart`，
   残留 staging 中间副本启动时清理。就绪核验轮次不持久化，重启后由首个
   探针或发布事件重新触发。
8. 未做浏览器自动化截图（环境无浏览器）；前端逻辑经 `node --check` 与
   全部 API 联调验证，页面 HTML/JS/CSS 均由 Flask 正常返回。
9. 按要求本次只交付工作区改动，**未创建 git commit**；如需提交可再执行。
