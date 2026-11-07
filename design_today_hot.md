# 设计文档：各平台「今日热歌」置顶到「主题与场景」

> 状态：设计阶段，未实现（纯方案，不改动任何代码）
> 触发需求：用户希望「主题与场景」顶部有一块「今日热歌」，每个平台（网易云/QQ/酷狗/酷我/咪咕）各拉一份当天热歌榜，固定置顶。

---

## 一、可行性结论：5 个平台都有专门的「热歌 / 排行榜」游客接口

全部为**公开网页接口、游客身份（无 cookie）**，且榜单**每日更新**，天然等于「当天的热歌」。无需登录态。

| 平台 | 专属热歌接口（游客可拉） | 关键参数 | 当日性 |
|---|---|---|---|
| 网易云 wy | `/api/playlist/detail?id=<歌单ID>`（榜单即歌单） | 热歌榜 `id=3778678`、新歌榜 `3779629`、飙升榜 `19723756` | 每日刷新 ✅ |
| QQ 音乐 tx | `c.y.qq.com/v8/fcg-bin/fcg_v8_toplist_cp.fcg?topid=<id>` | 热歌榜 `topid` 待实测确认（飙升榜为 26，热歌榜通常为 27） | 每日刷新 ✅ |
| 酷狗 kg | `m.kugou.com/rank/info/?rankid=<id>&page=1&json=true` 或 `mobilecdnbj.kugou.com/api/v3/rank/song?rankid=<id>` | 热歌榜 `rankid` 待实测确认 | 每日刷新 ✅ |
| 酷我 kw | `www.kuwo.cn/api/www/bang/bang/musicList?bangId=<id>&pn=&rn=` | 热歌榜 `bangId=93` ✅ 已确认 | 每日刷新 ✅ |
| 咪咕 mg | `/migu/top/?topId=<id>`（尖叫热歌榜）或通过 cms 官方榜 | 尖叫热歌榜 `topId=2` ✅ 已确认（新歌榜=1） | 每日刷新 ✅ |

注：每日推荐 / discovery 类（如网易云 `discovery/recommend/songs`）**需登录**，匿名返回空，故一律走「排行榜」而非「每日推荐」。

关键认知：**现有 TuneSync 的「平台歌单拉取」是「关键词搜歌单 → 选一个歌单 → 拉它的曲目」**，而「热歌榜」本身就是一份直接可用的曲目清单，不需要先搜歌单。所以这是一条与现有 search 并列的新数据通路（`source: toplist`）。

---

## 二、数据模型改动（设计）

`categories.yaml` 现有条目结构：`{ code, name, group }`，其中 `group` 取值 `special | activity | mood | style`。

新增可选字段（向后兼容，老条目不受影响）：

- `source`：`search`（默认，现有逻辑）| `toplist`（直连排行榜）
- `platform`：`wy | tx | kg | kw | mg`
- `toplist_ref`：平台侧的榜单 ID（字符串，因为酷狗/咪咕是字符型）

新增分组 `hot`，并在前端 `GROUP_ORDER` 中**排到最前**（在 `special` 之前），实现「置顶」。

示例 entries：

```yaml
# ── 今日热歌（置顶，每平台各一份）────────────────────
- { code: hot_wy, name: 网易云热歌,   group: hot, source: toplist, platform: wy, toplist_ref: "3778678" }
- { code: hot_tx, name: QQ音乐热歌,  group: hot, source: toplist, platform: tx, toplist_ref: "<待实测>" }
- { code: hot_kg, name: 酷狗热歌,    group: hot, source: toplist, platform: kg, toplist_ref: "<待实测>" }
- { code: hot_kw, name: 酷我热歌,    group: hot, source: toplist, platform: kw, toplist_ref: "93" }
- { code: hot_mg, name: 咪咕热歌,    group: hot, source: toplist, platform: mg, toplist_ref: "2" }
# 可选：跨平台聚合一份（去重后合成一张「今日热歌·全平台」）
- { code: hot_all, name: 全平台热歌, group: hot, source: toplist, platform: all }
```

---

## 三、后端改动点（设计，不实现）

1. **`platforms.py` 新增 `fetch_toplist(platform, ref)`**
   - 按平台分发到各自排行榜接口（见上表），返回统一曲目列表：
     `[{ name, artist, album?, cover?, duration? }, ...]`
   - 复用现有各平台的请求头 / 签名 / 容错（如咪咕 md5 sign、酷我单引号 JSON 解析）。
   - 失败抛 `PlatformError`（与现有 search 同源），上层提示「该平台热歌榜暂不可用」。

2. **「平台歌单拉取」流水线增加 `toplist` 分支**
   - 现有：`scene → 关键词搜歌单 → 选歌单 → 拉曲目 → 匹配/下载/刮削/写入`。
   - 新增：`scene(source=toplist) → fetch_toplist(platform, ref) → 得到曲目 → 直接进入匹配/下载/刮削/写入`。
   - 该分支下「歌单」即榜单本身（如「云音乐热歌榜」），曲目即榜单曲目；命名仍走现有模板（`{platform}` `{name}` `{date}` 可用）。

3. **按天缓存**
   - 每个 `platform + ref` 的榜单结果缓存，**TTL = 当天结束**（或 6–12h）。
   - 理由：榜单每日更新，缓存可避免每次执行都打接口；跨天自动失效拉新榜。

4. **「不重样」去重的适配**
   - 现有去重按「歌单名」+ 全局曲目硬排除。
   - 热歌榜每天曲目高度重叠（尤其网易云），若每次都整张重推会刷屏。设计两种可选项（后续实现时由用户选）：
     - A. **整张重推**（默认，最贴近「今日热歌」语义，每天就是今天的榜）；
     - B. **轻量去重**：跳过近 24h 已推过的曲目，只补新上榜的歌。
   - 实现层面：toplist 场景的 dedup key 由「歌单名」改为「曲目指纹」，复用现有 `excluded` 表即可。

---

## 四、前端改动点（设计，不实现）

1. **`store.js`**：`GROUP_ORDER` 首项加 `'hot'`；`GROUP_LABELS` 加 `hot: '今日热歌'`。
2. **「主题与场景」展示**：`hot` 组渲染在最上方，可加「🔥 今日」小角标区分。勾选逻辑、全选/反选、合并/单独推送**完全复用现有**，因为对前端来说它只是一个普通 `scene`（带 `source/platform/ref` 元数据，前端不需关心）。
3. **预览卡（RunPreviewCard）**：对 `source=toplist` 的 scene，预览文案从「将搜索『xxx』歌单」改为「将拉取「网易云热歌榜」（今日更新）」。
4. **来源平台联动**：`hot_all`（聚合）在流水线层会依次拉 5 个平台再合并去重；前端无需特殊处理，只把 `hot_all` 当作一个普通 scene。

---

## 五、与现有「音乐源熔断」的关系

- 若某平台热歌接口连续失败被熔断（`health=down`），该平台的 toplist scene 会被**自动跳过**，不影响其他平台；恢复后下一次执行自动复活（调度器每 30 分钟探活）。与现有熔断机制天然兼容，无需改动。

---

## 六、待确认 / 风险

1. **需实测确认的榜单 ID**：QQ 热歌榜 `topid`、酷狗热歌榜 `rankid`（搜索结果给的是示例值，非真实热歌榜 ID）。实现前需各平台网页抓一次真实 ID。
2. **榜单曲目数**：各平台热歌榜通常 100 首，若 `tracks_per_playlist` 设小（如 30），需决定「取前 N 首」还是「随机/按热度采样」。
3. **版权 / 可下载性**：热歌榜头部多为大热新歌，本地匹配成功率可能低于老歌单，需观察实下载率；必要时对 toplist 场景放宽匹配阈值或允许直链兜底。
4. **是否要「全平台聚合」那一档**：用户原话是「每个平台」，故以每平台各一份为主；聚合档作为可选增强。

---

## 七、实现顺序（将来做，本次不动）

1. 实测补齐 5 个平台的真实榜单 ID（写进本文件表格）。
2. `platforms.py` 加 `fetch_toplist` + 单测（mock 返回）。
3. 流水线加 `toplist` 分支 + 按天缓存 + dedup 适配。
4. `categories.yaml` 加 `hot` 组 entries。
5. 前端 `store.js` 分组 + 预览文案。
6. 端到端验证：各平台热歌榜能否拉到、写入 Navidrome / 飞牛、命名符合预期、熔断跳过生效。
