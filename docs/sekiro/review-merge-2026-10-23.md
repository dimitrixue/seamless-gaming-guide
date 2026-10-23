# 2026-10-23 审核集增量与预标注

原有131帧保留；两集FightinCowboy共182张原始候选帧，筛选后加入132帧，当前审核集共263帧。37帧菜单、加载、弹窗或严重遮挡移至排除清单；另13帧是同一片段内1.5秒以内的场景切换连拍，保留代表帧引用。这不是感知相似度去重，原图和视频未删除。

新132帧按20个连续路线片段提供地区、子区域和关联鬼佛猜测：84帧位置支持较强，48帧中等。候选来自本轮逐张查看全部182张缩略图、个别原图及可疑转场的原片补查，并用篝火地图实体名/ID对齐；没有调用额外视觉模型API，也没有取得字幕。片段规则由本轮AI观察编写，重复生成不会重新理解未见过的视频，不能称为自动视觉识别率提升。

地区候选包括主城阶梯、废弃地牢、地下水道、破旧寺院、天守阁屋顶、武士候命室、遗冢、白蛇神社、贮水城区和苇名流道场。白蛇神社的补查证据为第7集原片430秒的鬼佛菜单“Great Serpent Shrine”，保存在 `.local/sekiro-map-audit/english-walkthroughs/contact-sheets/07-430s.jpg`。已在390–444秒单独分段，不能把全集当成遗冢。

阶段统一先提出“主城前期探索／弦一郎战前候选”和“初访期／内府入侵前候选”，支持程度中等；依据为这些连续素材的敌群、地标与血条线索。天色保持unknown，不凭天空颜色确定精确剧情进度。候选不代表所有敌人仍存活、所有鬼佛已开启或物品未被取得。旧131帧仍保留10帧对象/路线候选和121帧无充分线索的状态，本轮没有把旧未知项强行填满。

审核页默认显示“本次新视频／按连续片段审核”，每段展示首、中、尾图，点击原图可放大。可以修改位置/阶段后接受本段待审帧；也可以展开全部帧、筛选锚点与转场、逐帧修正或保留待确认。批量操作不会覆盖已审或已单独编辑帧，不填写“画面可见对象”或“附近地图候选”。这20个单元减少的是重复填写和点击，不能代替对片段内部异常的抽查。

旧浏览器审核按candidateId、视频哈希、帧哈希迁移；新存储键不依赖清单digest。支持导入旧JSON和导出schema v3。保留旧localStorage键，避免升级时抹掉旧记录。审核数据仍是当前浏览器的本地记录，建议结束时导出JSON。

重建：

```powershell
node scripts/sekiro-pilot-review.mjs
node scripts/sekiro-pilot-prelabel.mjs
npm test
npm run test:sekiro-review
```

候选规则：`docs/sekiro/fightincowboy-pilot-hypotheses.json`，绑定两个原片SHA-256。地区推测独立保存在locationHypothesis，不会自动把review.status改为accepted。未保存原始PTS的30秒采样帧时间仅作名义时间，允许约±15秒误差；场景帧保留原PTS。区域候选以实际看过的本帧线索为准；后续高精度视频定位应重新生成带真实选帧PTS的采样记录。

产物：`.local/sekiro-map-audit/pilot-review/` 下的 `candidate-frames.jsonl`、`excluded-frames.jsonl`、`review-set.json`、`prelabel-report.json`、`index.html`。备份在 `.local/backups/review-merge-20261023-135659/`。页面为 `http://127.0.0.1:8765/.local/sekiro-map-audit/pilot-review/index.html`。

验证：31项Vitest和18项Node测试通过；Edge无头浏览器检查旧审核迁移、批量裁决、单帧修改保护、可见/附近分离、刷新持久化、展开、导出、回待审不复活旧状态、手机宽度无横向溢出和263帧文件路径。浏览器测试使用独立临时上下文，不写入用户实际审核记录。
