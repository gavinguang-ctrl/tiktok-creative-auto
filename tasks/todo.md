# 产品URL自动填充 + 人脸过滤上传

## 目标
调整输入顺序：优先输入产品URL。点「自动填充」后，后端在 products/create 页执行：
1. 进入 products/create 页，填入产品URL，确认（自动导入）
2. 「描述你销售的商品」点 AI建议 → 取文字 → 回填我们的商品详情
3. 「分享能突出商品主要卖点的关键词」点 AI建议 → 回填商品卖点（不可点则留空）
4. 「想要出现在视频中的媒体素材」取图片 → 人脸识别删除有脸的 → 剩余加入上传列表

接入方式：新建独立自动化模块（不影响现有趋势生成流程）
人脸过滤：OpenCV Haar 正面人脸本地检测

## 实施步骤

### Phase 1: 人脸过滤服务（独立可测）
- [ ] services/face_filter.py: has_face(path), filter_face_images(paths) -> (kept, removed)
- [ ] 单测：用本地样本图验证检测

### Phase 2: 自动填充模块
- [ ] config.py: PRODUCT_CREATE_URL 常量
- [ ] browser/product_create.py:
  - fill_product_url(page, url) — 填 ks-input(placeholder=输入链接)，等导入成功
  - grab_ai_suggestion(page, section_label) — 点该区块 AI建议→使用此建议→读取值；不可点返回""
  - collect_media_images(page) — 取媒体素材区 img src 列表
  - download_images(page, urls) — 浏览器内 fetch→base64→存 UPLOADS_DIR
  - autofill_from_url(page, url, on_progress) -> dict
- [ ] 用真实URL通过 CDP 实测，锁定选择器

### Phase 3: API
- [ ] main.py: POST /api/autofill (product_url) → 跑模块 → 下载图 → 人脸过滤 → 返回 {product_details, selling_points, image_paths, removed_count}

### Phase 4: 前端
- [ ] index.html: 产品链接移到表单顶部，加「自动填充」按钮 + 状态区
- [ ] app.js: autofill() 调接口，回填 productDetails/sellingPoints/uploadedImagePaths/imageList

### Phase 5: 验证
- [x] 真实URL端到端：填充文字正确、有脸图被剔除、剩余图进列表
- [x] 现有趋势生成流程不受影响

---

## Review（2026-06-15）

### 完成
- services/face_filter.py：OpenCV Haar 正面+侧脸检测，修复中文路径 imread 问题（np.frombuffer+imdecode）
- browser/product_create.py：填URL→等导入→AI建议(描述/卖点)→收集媒体图→页内fetch下载→人脸过滤
- main.py：POST /api/autofill
- 前端：产品链接移到表单顶部 + 「自动填充」按钮 + 状态区；app.js autofillFromUrl()；CSS

### 端到端验证（真实URL vt.tiktok.com/ZS92pHssqy4WV-Jeqcb）
- 商品描述：767字，单份无重复（修复了"使用此建议"追加导致的翻倍 bug — 应用前先清空输入框）
- 商品卖点：空（该商品无关键词建议，符合"不可点则为空"）
- 媒体图：下载9张 → 剔除2张含人脸 → 保留7张，全部确认无人脸且文件存在

### 关键修复
1. OpenCV 中文路径：np.frombuffer + cv2.imdecode
2. AI建议真实触发按钮是 textarea 底部 overlay 的 ks-button，不是 tooltip slot 内的 span
3. "使用此建议"是追加而非替换 → 应用前清空已导入文本

---

## 追加需求（2026-06-15 第二轮）：商品名称 + 评论手持图

### 需求
- 抓取商品详情页 H1 商品名称 → 填入 products/create 商品名称字段
- 评论区图片中，用 Gemini 视觉判断「有人手持商品 且 无人脸」，选前3张加入上传
- 不够1张则点「+N」展开更多；至少要1张手持图（底线）

### 实现
- services/vision_filter.py：classify_image（Gemini gemini-3-flash-preview，复用12315的vectorengine代理key，importlib按文件路径加载12315/config.py避免与本项目config冲突；45s超时）+ download_public_image（urllib公开下载评论CDN图）
- browser/product_page.py：read_product_name / collect_review_photo_urls(:300:300模板) / expand_reviews / click_plus_overlays / select_review_images(want=3) / scrape_product_page
- browser/product_create.py：fill_product_name + autofill_from_url 末尾接入抓名称&评论图
- 前端：回填 productName，状态显示「商品图N张+评论手持图N张」

### 关键发现/坑
- Gemini key 是 vectorengine.ai 代理 key（sk-开头），必须带 GEMINI_BASE_URL
- importlib 按路径加载12315/config，否则 sys.path/cwd 会错配到本项目config
- 评论图是公开CDN（urllib直接下），但跨域页内fetch会失败 → 改服务端urllib下载
- 评论缩略图用 :300:300 模板，商品大图用 :1000/:1254 → 用模板区分
- 页内fetch大WEBP的btoa字符循环会损坏 → 改 FileReader→DataURL（已修 download_images）

### 端到端验证（真实URL，通过 /api/autofill）
- 商品名称：Serbuk Gantian Makanan Goncang Protein... ✓ 抓自H1并填入名称字段
- 商品描述：767字单份 ✓
- 商品卖点：空（该商品无关键词建议）
- 商品图：9下载→剔除2张人脸→保留7张 ✓
- 评论手持图：从19张评论图中Gemini筛出3张「手持商品+无人脸」✓
- 总上传：10张（7商品图+3评论图），文件均存在 ✓
- 全程372s（受 vectorengine 代理速度限制）

### 加速优化（2026-06-15 第三轮）
- 评论图分类并发化：asyncio.to_thread + Semaphore(12)，单测 330s→45s（7x）；client懒初始化加 threading.Lock
- URL导入等待：原死等80s（成功文案检测不到）→ 改为检测「描述textarea已填充/媒体图已加载/成功文案」任一即退出，省~70s
- AI建议无建议时轮询 16s→10s，且未应用时跳过5s读重试
- 结果按页面原始顺序取前N，保持「前3张」语义
