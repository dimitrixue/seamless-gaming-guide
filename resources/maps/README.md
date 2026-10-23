# 同底图地图包

`manifest.json` 是受版本管理的本地地图包清单，发行时复制到 `resources/maps`。默认 `packs: []`：当前仓库没有获得并核对可再分发的、与游戏小地图同源的社区底图。不能把结构名称、网页缩略图或手绘结构图作为可像素定位的底图，也不能把合成测试结果当成 Minecraft 定位质量。

接入一个真实地图包：

1. 取得允许使用和再分发的 PNG 底图，确认与目标游戏小地图样式一致。放在本目录，仅允许普通文件名（例如 `desert-world-01.png`），长宽各 64–1200 像素、文件不超过 8 MiB。需由提供者确认具体世界/实例、UI 配置和适用游戏版本；随机生成结构并不共享同一世界底图。
2. 在知识库 catalog 的对应游戏/地图/楼层内增加包条目。每个世界/实例必须具有能区分的地图 ID；不要让不同实例共用一个笼统结构 ID。所有条件 ID / 值必须存在于知识库 catalog。
3. 在清单的 `packs` 数组内写入下述字段。应用只按确认游戏、地图、楼层、游戏版本加载；底图前置条件未知会要求确认，不把未知当已满足。
4. 重启开发应用，或重新打包发行版。安装后先用独立截图确认误差和拒识表现，再用于真实提示。

下面是格式示例，不是可直接使用的真实地图数据；URL、许可、版本、坐标、POI 和通行图均需换成审核后的实际数据：

```json
{
  "id": "world-01-surface-v1",
  "game_id": "minecraft-java",
  "map_id": "desert-pyramid",
  "floor_id": "exterior",
  "version": "map-data-1",
  "game_versions": ["1.21.1"],
  "title": "示例格式，需替换为具体实例",
  "image": "world-01.png",
  "width": 360,
  "height": 360,
  "coordinate_system": "image-pixels",
  "source": { "title": "实际素材作者与页面", "url": "https://example.org/replace-me", "license": "实际许可及署名要求" },
  "prerequisites": [{ "condition_id": "intact", "value": "yes" }],
  "pois": [{ "id": "entrance", "name": "经核查的入口地标", "point": { "x": 260, "y": 180 }, "radius": 150, "prerequisites": [] }],
  "graph": {
    "nodes": [
      { "id": "landing", "point": { "x": 180, "y": 180 }, "radius": 12 },
      { "id": "entry", "point": { "x": 260, "y": 180 }, "radius": 12 }
    ],
    "edges": [{ "from": "landing", "to": "entry", "prerequisites": [] }]
  }
}
```

坐标原点在图片左上，x 向右，y 向下。单位始终是底图像素，没有虚构米数、世界坐标或指南针方向。

- `version` 是地图数据版本；`game_versions` 是适用游戏版本。改图后必须更新数据版本。
- POI 的 `radius` 是检索范围；误差圈与此范围相交才算附近。不代表可达。POI 条件已知不满足时隐藏；未知时标记待确认。
- 节点 `radius` 必须是作者验证的、与节点连通的通行区域半径。整个位置误差圈必须唯一落入一个节点区域才允许接入路线，不能靠最近节点直线吸附穿墙。
- 边是有向连接；双向通路必须分别声明两条边。边所画直线仅表达连接，不保证沿线像素全部可走；弯路需增加中间节点。电梯或门条件写在对应边中。
- 图限制在单楼层；不自动拼接跨层路线。跨层需要独立数据设计和验收。
- 没有经核查的可达数据请设 `graph: null`，程序仅返回底图区域与地标方向。
- 玩家标记由用户在小地图预览中点选；圆形小地图需勾选圆形选项。不支持自动辨认任意 UI 的玩家图标或从图标推测朝向。

自动化使用 `.local/artifacts/localization-maps/` 的原创合成图片，不会写入本目录或发行版。测试专用目录覆盖变量仅在未打包且 `YINDUREN_TEST_MODE=true` 时生效。
