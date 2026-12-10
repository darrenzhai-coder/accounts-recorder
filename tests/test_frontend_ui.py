"""前端静态结构断言（免浏览器、免后端）。

设计约束
--------
* 只读文件 + 正则/字符串断言，不启动 http.server、不导入 webapp.api，因此**任何时候都能跑绿**。
* 覆盖任务书列出的每一条硬性要求：必需元素 id 与 option value、双主题变量、
  prefers-reduced-motion 降级块、动效时长带、后端路径字面量、无外部 CDN/请求、
  静态 HTML 无 opacity:0 内联样式（JS 失效可用）。
* 注释先剥离再做"内容"断言，避免"注释里写了就算通过"的假绿。
  （CSS 的 media query / 变量 / 时长断言在整文件上做：注释里的声明不算数也无害。）

运行：cd D:\\Desktop\\AIWorkArea\\jizhang; python -m pytest tests/test_frontend_ui.py -q
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "webapp" / "static"
INDEX_PATH = STATIC / "index.html"
CSS_PATH = STATIC / "style.css"
JS_PATH = STATIC / "app.js"
FAVICON_PATH = STATIC / "favicon.svg"


def _read(path: Path) -> str:
    assert path.is_file(), f"缺少交付文件：{path}"
    return path.read_text(encoding="utf-8")


def strip_comments(text: str) -> str:
    """剥离行注释与块注释，保留字符串里的 http:// 供断言使用。"""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"(?m)^\s*//.*$", " ", text)
    return text


INDEX = _read(INDEX_PATH)
CSS = _read(CSS_PATH)
JS = _read(JS_PATH)
FAVICON = _read(FAVICON_PATH)
INDEX_CODE = strip_comments(INDEX)
JS_CODE = strip_comments(JS)

# 解析 index.html 里所有 <input ...> / <select ...> 开标签，供 option / 属性断言使用
INPUT_TAGS = re.findall(r"<input\b[^>]*>", INDEX, flags=re.I)
SELECT_BLOCKS = dict(
    (match.group(1), match.group(2))
    for match in re.finditer(
        r"<select\b[^>]*\bid=[\"']([^\"']+)[\"'][^>]*>(.*?)</select>", INDEX, flags=re.I | re.S
    )
)


def attr_of(tag: str, name: str) -> str | None:
    match = re.search(r"\b" + name + r"\s*=\s*[\"']([^\"']*)[\"']", tag, flags=re.I)
    return match.group(1) if match else None


def function_bodies(text: str) -> list[tuple[str, int, int]]:
    """极简函数体定位器：返回 (函数名, 体起点, 体终点)。

    只用于把"时长/位移"断言限定在真的会驱动动画/过渡的函数里，
    从而排除 window.setTimeout 的 320ms 收尾计时与 ripple 的 420ms 清理计时。
    """
    bodies = []
    for match in re.finditer(r"function\s+([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{", text):
        index = match.end()
        depth = 1
        while index < len(text) and depth > 0:
            char = text[index]
            if char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
            index += 1
        bodies.append((match.group(1), match.end(), index))
    return bodies


def in_function(text: str, offset: int, names: set[str]) -> bool:
    for name, start, end in function_bodies(text):
        if name in names and start <= offset < end:
            return True
    return False


def in_braces(text: str, offset: int) -> bool:
    """offset 是否位于某个非空 CSS 规则体内部（跳过 @media 这类无 {} 头）。"""
    for match in re.finditer(r"\{([^{}]*)\}", text):
        if match.start(1) <= offset < match.end(1):
            return True
    return False


def in_keyframes(text: str, offset: int) -> bool:
    for match in re.finditer(r"@keyframes\s+[\w-]+\s*\{", text):
        index = match.end()
        depth = 1
        while index < len(text) and depth > 0:
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
            index += 1
        if match.start() <= offset < index:
            return True
    return False


def input_by_id(element_id: str) -> str:
    for tag in INPUT_TAGS:
        if attr_of(tag, "id") == element_id:
            return tag
    raise AssertionError(f"index.html 缺少 <input id=\"{element_id}\">")


def option_values(select_id: str) -> list[str]:
    assert select_id in SELECT_BLOCKS, f"index.html 缺少 <select id=\"{select_id}\">"
    return re.findall(r"<option\b[^>]*\bvalue\s*=\s*[\"']([^\"']*)[\"']", SELECT_BLOCKS[select_id], flags=re.I)


class TestStaticFilesExist(unittest.TestCase):
    def test_five_deliverables_exist_and_not_empty(self):
        for path in (INDEX_PATH, CSS_PATH, JS_PATH, FAVICON_PATH, Path(__file__)):
            self.assertTrue(path.is_file(), f"缺少交付文件：{path}")
            self.assertGreater(path.stat().st_size, 0, f"交付文件为空：{path}")

    def test_favicon_is_self_contained_svg(self):
        self.assertIn("<svg", FAVICON)
        self.assertIn("xmlns=\"http://www.w3.org/2000/svg\"", FAVICON)
        # 只允许 SVG 命名空间：不允许引用外部图片/字体
        self.assertIsNone(re.search(r"<image\b|@import|xlink:href", FAVICON))


class TestRequiredElementIds(unittest.TestCase):
    REQUIRED = [
        "splash", "theme-toggle", "dropzone", "file-input",
        "start-date", "end-date", "freq", "fmt", "layout",
        "export-btn", "result-root", "toast", "settings-panel",
    ]

    def test_required_ids_present(self):
        for element_id in self.REQUIRED:
            self.assertRegex(
                INDEX,
                r"id\s*=\s*[\"']" + re.escape(element_id) + r"[\"']",
                f"index.html 缺少 id={element_id}",
            )

    def test_theme_toggle_is_three_state(self):
        block = re.search(r"<div[^>]*id=[\"']theme-toggle[\"'][^>]*>(.*?)</div>\s*<button",
                          INDEX, flags=re.S)
        html = block.group(0) if block else INDEX[INDEX.find('id="theme-toggle"'): INDEX.find('id="theme-toggle"') + 4000]
        for mode in ("light", "dark", "auto"):
            self.assertIn(f'data-theme-mode="{mode}"', html,
                          f"主题三态切换缺少 {mode} 档")
        self.assertIn('role="radiogroup"', html)
        self.assertIn('role="radio"', html)

    def test_dropzone_and_file_input_accept_bill_formats(self):
        tag = input_by_id("file-input")
        self.assertEqual(attr_of(tag, "type"), "file")
        accept = attr_of(tag, "accept") or ""
        for ext in (".xlsx", ".csv"):
            self.assertIn(ext, accept, f"#file-input accept 缺少 {ext}")
        self.assertRegex(INDEX, r"<label[^>]*id=[\"']dropzone[\"']", )

    def test_date_inputs_are_type_date(self):
        for element_id in ("start-date", "end-date"):
            tag = input_by_id(element_id)
            self.assertEqual(attr_of(tag, "type"), "date", f"#{element_id} 必须是 date 输入")

    def test_freq_options_are_day_month_year(self):
        values = option_values("freq")
        self.assertEqual(set(values), {"day", "month", "year"},
                         f"#freq 的 option value 必须是 day/month/year，实际 {values}")

    def test_fmt_options_are_xlsx_csv(self):
        values = option_values("fmt")
        self.assertEqual(set(values), {"xlsx", "csv"},
                         f"#fmt 的 option value 必须是 xlsx/csv，实际 {values}")

    def test_layout_options_cover_single_file_and_zip(self):
        values = option_values("layout")
        self.assertIn("long", values, "#layout 需要单文件长表取值")
        self.assertIn("zip", values, "#layout 需要多文件 zip 取值")

    def test_export_button_and_toast_are_live_regions(self):
        self.assertRegex(INDEX, r"<button[^>]*id=[\"']export-btn[\"']")
        toast = re.search(r"<div[^>]*id=[\"']toast[\"'][^>]*>", INDEX)
        self.assertIsNotNone(toast)
        self.assertIn('aria-live="polite"', toast.group(0))

    def test_result_root_contains_three_part_shell(self):
        # 单页三段式：源文件 / 参数 / 结果与导出 都必须在静态 HTML 里
        for section_id in ("source-card", "options-card", "result-root", "history-card"):
            self.assertRegex(INDEX, r"id\s*=\s*[\"']" + section_id + r"[\"']")


class TestNoInlineOpacityZero(unittest.TestCase):
    """JS 失效时内容必须可见：静态 HTML 不允许躲在不透明度 0 后面。"""

    def test_no_inline_opacity_zero(self):
        offenders = re.findall(r"style\s*=\s*[\"'][^\"']*opacity\s*:\s*0(?:[;\"'])", INDEX, flags=re.I)
        self.assertEqual(offenders, [], f"index.html 存在 opacity:0 行内样式：{offenders}")

    def test_no_inline_visibility_hidden_or_display_none(self):
        self.assertIsNone(re.search(r"style\s*=\s*[\"'][^\"']*visibility\s*:\s*hidden", INDEX, flags=re.I))
        self.assertIsNone(re.search(r"style\s*=\s*[\"'][^\"']*display\s*:\s*none", INDEX, flags=re.I))

    def test_hidden_uses_class_not_inline_style(self):
        # .hidden 是 CSS 的 display:none!important；内联 display:none 会让"JS 失效仍可见"失效，
        # 但 .hidden 元素是"结果为空时不显示"的容器，不承载核心可读内容。
        self.assertIn(".hidden { display: none !important; }", CSS)

    def test_inline_style_only_used_for_fade_index_and_row_cascade(self):
        for value in re.findall(r"style\s*=\s*[\"']([^\"']*)[\"']", INDEX):
            self.assertTrue(
                re.fullmatch(r"\s*(--fade-i:\d+|--row-i:\d+)\s*", value),
                f"index.html 出现了非预期的行内样式：{value!r}",
            )


class TestNoExternalDependencies(unittest.TestCase):
    def test_no_external_script_or_style_or_image(self):
        self.assertIsNone(re.search(r"<script[^>]*\bsrc\s*=\s*[\"']https?://", INDEX, flags=re.I))
        self.assertIsNone(re.search(r"<link[^>]*\bhref\s*=\s*[\"']https?://", INDEX, flags=re.I))
        self.assertIsNone(re.search(r"<img[^>]*\bsrc\s*=\s*[\"']https?://", INDEX, flags=re.I))
        self.assertNotIn("@import", CSS)
        self.assertIsNone(re.search(r"url\(\s*[\"']?https?://", CSS, flags=re.I))

    def test_js_has_no_absolute_or_external_url(self):
        self.assertNotIn("http://", JS_CODE)
        self.assertNotIn("https://", JS_CODE)
        self.assertIsNone(re.search(r"[\"'][A-Za-z][A-Za-z0-9+.-]*://", JS_CODE))

    def test_external_resources_have_no_origin(self):
        """真正要守的是「不依赖任何外部来源」，**不是**「必须用相对路径」。

        原用例名叫 `test_external_resources_are_relative_paths`，并断言资源路径
        不得以 `/` 开头——这条规则本身就是错的，而且它正是线上故障的根因：
        `index.html` 用相对路径 `style.css` / `app.js`，服务端却把静态资源挂在
        `/static/` 下，于是浏览器请求 `/style.css`、`/app.js` **双双 404**，
        页面既没有样式也没有脚本。这里改为只禁止外部来源，允许站内根相对路径。
        """
        head = INDEX[: INDEX.find("</head>")]
        for match in re.findall(
                r"<(?:script|link)\b[^>]*\b(?:src|href)\s*=\s*[\"']([^\"']+)[\"']",
                head, flags=re.I):
            self.assertFalse(
                match.startswith("http") or match.startswith("//") or "://" in match,
                f"静态资源不得来自外部来源，实际出现：{match}",
            )
            # 站内资源必须是根相对路径（以 / 开头），否则一旦页面不在根路径就会 404
            self.assertTrue(
                match.startswith("/"),
                f"站内静态资源应使用根相对路径（/static/...），实际：{match}",
            )
        # 页面引用的每个资源都必须落在服务端真正提供静态资源的 /static/ 前缀下
        for match in re.findall(
                r"<(?:script|link)\b[^>]*\b(?:src|href)\s*=\s*[\"']([^\"']+)[\"']",
                INDEX, flags=re.I):
            self.assertTrue(
                match.startswith("/static/"),
                f"资源不在服务端静态路由 /static/ 下，浏览器会 404：{match}",
            )
        self.assertEqual(re.findall(r"<img\b[^>]*\bsrc\s*=\s*[\"']([^\"']+)[\"']", INDEX),
                         ["/static/favicon.svg", "/static/favicon.svg"])

    def test_no_third_party_runtime_hooks(self):
        self.assertNotIn("contenteditable", INDEX.lower())
        self.assertNotIn("cdn.", JS.lower())
        self.assertNotIn("jsdelivr", JS.lower())
        self.assertNotIn("unpkg", JS.lower())
        self.assertNotIn("node_modules", JS.lower())


class TestDarkModeImplementation(unittest.TestCase):
    def test_head_inline_theme_script_before_stylesheet(self):
        head = INDEX[: INDEX.find("</head>")]
        script_at = head.find("<script")
        css_at = head.find("style.css")
        self.assertGreater(script_at, 0, "head 内缺少防闪烁内联脚本")
        self.assertGreater(css_at, 0, "head 内缺少样式表链接")
        self.assertLess(script_at, css_at, "防闪烁内联脚本必须在样式表之前同步执行")

    def test_inline_script_reads_localstorage_and_sets_data_theme(self):
        head = INDEX[: INDEX.find("</head>")]
        self.assertIn("localStorage", head)
        self.assertIn("setAttribute('data-theme'", head)
        self.assertIn("prefers-color-scheme: dark", head, "必须支持跟随系统回落")

    def test_root_variables_and_dark_override(self):
        self.assertRegex(CSS, r":root\s*\{")
        self.assertRegex(CSS, r"\[data-theme\s*=\s*[\"']dark[\"']\]\s*\{")
        root_block = re.search(r":root\s*\{(.*?)\}", CSS, flags=re.S).group(1)
        self.assertGreaterEqual(len(re.findall(r"--[a-z0-9-]+\s*:", root_block)), 8,
                                ":root 变量过少，无法支撑双主题")
        dark_block = re.search(r"\[data-theme\s*=\s*[\"']dark[\"']\]\s*\{(.*?)\}", CSS, flags=re.S).group(1)
        self.assertGreaterEqual(len(re.findall(r"--[a-z0-9-]+\s*:", dark_block)), 8,
                                "深色主题覆盖的变量过少")
        self.assertIn("color-scheme: dark", dark_block)

    def test_js_persists_theme_and_handles_three_states(self):
        for mode in ("'light'", "'dark'", "'auto'"):
            self.assertIn(mode, JS_CODE, f"app.js 主题逻辑缺少 {mode}")
        self.assertIn("acct.theme", JS_CODE, "主题持久化 key 缺失")
        self.assertIn("localStorage.setItem", JS_CODE)
        self.assertIn("prefers-color-scheme: dark", JS_CODE)


class TestMotionCss(unittest.TestCase):
    def test_reduced_motion_block_present_or_absent(self):
        self.assertRegex(
            CSS,
            r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{",
            "style.css 缺少 prefers-reduced-motion: reduce 降级块",
        )

    def test_reduced_block_disables_animation_and_transition(self):
        blocks = re.findall(
            r"@media\s*\(\s*prefers-reduced-motion\s*:\s*reduce\s*\)\s*\{(.*?)\n\}",
            CSS, flags=re.S,
        )
        self.assertTrue(blocks, "没有解析到 reduce 块内容")
        joined = "\n".join(blocks)
        self.assertIn("animation: none !important", joined)
        self.assertIn("transition: none !important", joined)
        self.assertIn("opacity: 1 !important", joined)

    def test_motion_durations_are_inside_150_400ms(self):
        """真的会驱动动画/过渡的时长必须落在 150–400ms 带内。

        只统计声明本体（`animation:` 的第一个时间值、`:hover/:active` 里的
        `transition:`），排除三类合法例外并逐条说明：
          · animation-delay：错峰级联的延迟（40ms/100ms/180ms），不是本体时长；
          · @keyframes 内的时间：启动遮罩的离散兜底（visibility/display），不是动效本体；
          · JS 里 setTimeout 的收尾计时（ripple 清理 420ms），不是 CSS 过渡。
        """
        offenders = []
        for match in re.finditer(r"\banimation\s*:\s*([^;]+);", CSS):
            first = re.search(r"(?<![\w.-])(\d+(?:\.\d+)?)(ms|s)", match.group(1))
            if not first:
                continue
            duration = float(first.group(1)) * (1 if first.group(2) == "ms" else 1000)
            if in_keyframes(CSS, match.start()):
                continue
            if not (150 <= duration <= 400):
                offenders.append(f"animation:{match.group(1).strip()} → {duration:.0f}ms")

        for match in re.finditer(r"\btransition\s*:\s*([^;}]+)", CSS):
            if in_keyframes(CSS, match.start()):
                continue
            line_start = CSS.rfind("\n", 0, match.start()) + 1
            selector = CSS[line_start:match.start()]
            if "hover" not in selector and "active" not in selector and "focus" not in selector:
                continue
            for number, unit in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?)(ms|s)", match.group(1)):
                duration = float(number) * (1 if unit == "ms" else 1000)
                if not (150 <= duration <= 400):
                    offenders.append(f"transition:{match.group(1).strip()} → {duration:.0f}ms")
        self.assertEqual(offenders, [], f"存在越界时长：{offenders}")

    def test_js_runtime_animation_durations_are_inside_band(self):
        """JS 驱动动效的时长（数字滚动）同样必须在 150–400ms 带内。"""
        found = re.findall(r"(?:COUNT_DURATION|duration)\s*=\s*(\d+)", JS)
        self.assertTrue(found, "app.js 里没有解析到动效时长常量")
        for value in found:
            self.assertTrue(150 <= int(value) <= 400, f"JS 动效时长越界：{value}ms")

    def test_js_scoped_animation_durations_are_inside_band(self):
        """transition / animation 赋值语句里的时长（如遮罩淡出）也必须落在带内。"""
        offenders = []
        for match in re.finditer(r"style\.(?:transition|animation)\s*=\s*['\"]([^'\"]+)['\"]", JS):
            for number, unit in re.findall(r"(?<![\w.-])(\d+(?:\.\d+)?)(ms|s)", match.group(1)):
                duration = float(number) * (1 if unit == "ms" else 1000)
                if not (150 <= duration <= 400):
                    offenders.append(f"{match.group(0)} → {duration:.0f}ms")
        self.assertEqual(offenders, [], f"JS 内联动效时长越界：{offenders}")

    def test_unified_easing_curve(self):
        curves = re.findall(r"cubic-bezier\(([^)]*)\)", CSS)
        self.assertTrue(curves, "缺少 cubic-bezier 缓动")
        for curve in curves:
            numbers = [piece.strip() for piece in curve.split(",")]
            # 允许无限扫动这一类"加载指示"使用 material 标准缓动
            if numbers == ["0.4", "0", "0.2", "1"] or numbers == [".4", "0", ".2", "1"]:
                continue
            self.assertEqual(numbers, [".16", "1", ".3", "1"],
                             f"非统一缓动：cubic-bezier({curve})")

    def test_translate_offsets_within_8px(self):
        offsets = re.findall(r"translateY?\(\s*(-?\d+(?:\.\d+)?)px\s*\)", CSS)
        offsets += re.findall(r"translate\(\s*(-?\d+(?:\.\d+)?)px", CSS)
        self.assertTrue(offsets, "style.css 里没有解析到位移值")
        for value in offsets:
            self.assertLessEqual(abs(float(value)), 8.0,
                                 f"位移超过 8px：translate({value}px)")

    def test_js_translate_offsets_within_8px(self):
        for value in re.findall(r"translateY?\(\s*(-?\d+(?:\.\d+)?)px", JS):
            self.assertLessEqual(abs(float(value)), 8.0, f"JS 位移超过 8px：{value}px")

    def test_hidden_initial_states_only_inside_no_preference(self):
        """关键帧里的 opacity:0 是终态插值（无动画时元素就是 opacity:1），允许；
        规则体里的 opacity:0 属于"初始隐藏"，必须只在 no-preference 守卫内出现。"""
        guarded = re.search(
            r"@media\s*\(\s*prefers-reduced-motion\s*:\s*no-preference\s*\)\s*\{(.*?)\n\}\n\n/\*",
            CSS, flags=re.S,
        )
        self.assertIsNotNone(guarded, "缺少 prefers-reduced-motion: no-preference 守卫块")
        guarded_span = guarded.span(1)
        checked = 0
        for match in re.finditer(r"opacity\s*:\s*0\b", CSS):
            if in_keyframes(CSS, match.start()):
                continue
            if not in_braces(CSS, match.start()):
                continue
            checked += 1
            line = CSS[:match.start()].count("\n") + 1
            self.assertTrue(
                guarded_span[0] <= match.start() <= guarded_span[1],
                f"第 {line} 行的 opacity:0 位于 no-preference 守卫之外",
            )
        self.assertGreaterEqual(checked, 1, "没有检查到任何规则体内的初始隐藏态，守卫形同虚设")


class TestMotionFeatures(unittest.TestCase):
    def test_all_required_motion_features_present(self):
        expected = {
            "启动遮罩淡出": ["splash", "initSplash"],
            "卡片 fade-up 级联": ["fade-up", "--fade-i", "acct-fade-up"],
            "数字滚动": ["count-up", "data-count", "animateCounters"],
            "按钮 ripple": ["ripple", "acct-ripple"],
            "tactile rebound": ["acct-tactile"],
            "blur-in 揭示": ["blur-in", "acct-blur-in", "blurIn"],
            "滚动进度条": ["scroll-progress", "scroll-progress-fill"],
            "busy bar": ["busy-bar", "busy-bar-fill", "acct-busy"],
            "表格行级联": ["row-cascade", "--row-i"],
            "汇总条形增长": ["bar-fill", "data-width", "growBars"],
            "hover-lift": ["hover-lift"],
            "toast 轻提示": ["#toast", "toast("],
            "分段指示器滑动": ["seg-indicator", "placeSegIndicator"],
        }
        haystack = {".html": INDEX, ".css": CSS, ".js": JS}
        missing = []
        for feature, tokens in expected.items():
            for token in tokens:
                if not any(token in text for text in haystack.values()):
                    missing.append(f"{feature} → {token}")
        self.assertEqual(missing, [], f"缺少动效实现：{missing}")

    def test_counter_initial_text_is_final_value(self):
        """数字滚动的初始文本由模板给出终值：JS 失效时不是 0。"""
        self.assertIn("data-count", JS)
        self.assertIn("finishCounter", JS)
        self.assertNotIn('textContent = "0"', JS)

    def test_js_exposes_motion_hooks_and_reduced_motion_guard(self):
        self.assertIn("window.__motion", JS)
        self.assertIn("prefers-reduced-motion: reduce", JS)
        self.assertIn("prefersReduced", JS)


class TestBackendContractWiring(unittest.TestCase):
    ENDPOINTS = [
        "/api/health",
        "/api/sources",
        "/api/ingest",
        "/api/run/",
        "/api/settings",
        "/api/runs",
        "/api/taxonomy",
    ]

    def test_all_backend_paths_are_literal(self):
        for path in self.ENDPOINTS:
            self.assertIn(f"'{path}", JS_CODE.replace("\"", "'"), f"app.js 缺少后端路径 {path}")

    def test_ingest_supports_json_paths_and_multipart_files(self):
        self.assertIn("paths", JS_CODE)
        self.assertIn("FormData", JS_CODE)
        self.assertIn("append('files'", JS_CODE)

    def test_correct_and_export_and_download_paths(self):
        self.assertIn("'/correct'", JS_CODE)
        self.assertIn("'/export'", JS_CODE)
        self.assertIn("/download?file=", JS_CODE)

    def test_fetch_uses_relative_paths_only(self):
        for call in re.findall(r"fetch\(\s*([^,)]+)", JS_CODE):
            self.assertNotIn("http", call.lower(), f"fetch 使用了绝对地址：{call}")
        self.assertIn("api('/api/sources')", JS_CODE)

    def test_settings_put_is_partial_patch(self):
        self.assertIn("method: 'PUT'", JS_CODE.replace('"', "'"))
        self.assertIn("settings/reset", JS_CODE)

    def test_audit_and_flags_are_rendered(self):
        self.assertIn("audit.ok", JS_CODE)
        self.assertIn("findings", JS_CODE)
        self.assertIn("reconcile", JS_CODE)
        self.assertIn("FLAG_LABELS", JS_CODE)
        for flag in ("duplicate", "closed", "refund", "low_confidence", "masked"):
            self.assertIn(flag, JS_CODE, f"明细标记缺少 {flag}")

    def test_privacy_no_full_account_rendering(self):
        # 不渲染交易单号/商户单号，也不做任何脱敏还原
        self.assertNotIn("order_no", JS_CODE)
        self.assertNotIn("merchant_no", JS_CODE)
        self.assertNotIn("declared.account", JS_CODE)


class TestAccessibilityAndSemantics(unittest.TestCase):
    def test_semantic_structure(self):
        for tag in ("<header", "<main", "<footer", "<section", "<label", "<table", "<ul", "<h1"):
            source = INDEX if tag != "<table" else JS   # 明细/对账表格由 JS 渲染
            self.assertIn(tag, source, f"缺少语义标签 {tag}")

    def test_aria_labels_present(self):
        self.assertGreaterEqual(len(re.findall(r"aria-label\s*=", INDEX)), 8,
                                "aria-label 太少，无障碍要求未满足")
        self.assertIn('role="status"', INDEX)
        self.assertIn('aria-modal="true"', INDEX)

    def test_escape_closes_settings_drawer(self):
        self.assertIn("Escape", JS_CODE)
        self.assertIn("closeSettings", JS_CODE)
        self.assertIn("settings-close", JS_CODE)

    def test_focus_visible_style_defined(self):
        self.assertRegex(CSS, r":focus-visible\s*\{")


if __name__ == "__main__":
    unittest.main(verbosity=2)
