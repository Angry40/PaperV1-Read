'''
v2.0.7
更新日志：增加休眠功能
'''

import os, sys, gc
import M5
from M5 import *
import requests2
import json
import time
import ntptime
import network
import machine
from hardware import sdcard

import gc, time
#-----------临时内存监测-----------
def mem_report(tag=""):
    try:
        free = gc.mem_free()
        alloc = gc.mem_alloc()
        print("[MEM]", tag, "free=", free, "alloc=", alloc)
    except Exception as e:
        print("[MEM] report fail:", e)

WIFI_SSID = "xiaobai"       # 你的 WiFi SSID
WIFI_PASSWORD = "love1314"  # 你的 WiFi 密码
TIMEZONE_OFFSET = 8  # 北京时间 UTC+8

# 全局变量
canvas = None   # 书架用 canvas
canvas_0 = None   # 阅读用 canvas A
canvas_1 = None   # 阅读用 canvas B
canvas_2 = None   # 阅读用 canvas C (预渲染/回翻用)
# Triple buffer indices: prev/curr/next are indices into canvases list
prev_canvas_id = 2
current_canvas_id = 0
next_canvas_id = 1
canvases = [None, None, None]  # to be filled in setup
page_indicator = None # 页面指示器: 'bookshelf' 或 'reader'

# 跟踪画布内容有效性
canvas_has_content = [False, False, False]  # 对应canvases[0..2]是否已渲染有效内容

# 触摸防抖相关
last_touch_time = 0 # 上次触摸时间
is_touched = False # 是否正在触摸判定
debounce_ms = 200  # 防抖阈值（毫秒）
last_touch_pos = (-1, -1)    # 上次触摸位置

# 书架相关变量
last_title_update = 0  # 上次更新title的时间戳（毫秒）
book_list = [] #书架列表
book_areas = [] #书架点击查询表
page_index = 0        # 当前书架页码（从 0 开始）
page_size = 4         # 每页显示 4 本书
ip = None # 后端 IP 地址

# 阅读器相关配置（替换为动态分页参数）
# --------- 动态分页参数（替代固定 max_line_length / lines_per_page） ---------
STD_CHAR_WIDTH = 0      # 字体宽度
PAGE_TEXT_WIDTH = 0     # 实际可用文本宽度（像素）
PAGE_TEXT_HEIGHT = 0    # 实际可用文本高度（像素）
FONT_LINE_HEIGHT = 0    # 字体高度
LINE_GAP = 5            # 行距（+5px）
MAX_LINES_PER_PAGE = 0  # 每页最大行数（动态计算）
# 触控区域（x1,y1,x2,y2） 左半区为 prev，右半区为 next
touch_zones = {'prev': (0, 0, 540, 320), 'next': (0, 320, 540, 960)}    # 阅读翻页触控区域

# 阅读缓存
reader_pages = []    # 当前阅读页内容
reader_page_index = 0    # 当前页索引（number）
reader_book = None    # 当前正在阅读的 book dict
reader_chapter_index = None  # 当前章节索引（number）
chapter_cache = {}    # { chapter_index: pages_list }
MAX_CACHE_CHAPTERS = 3  # 缓存章节数
is_fetching = False         # 标记是否有网络请求正在进行
last_interaction_ts = time.ticks_ms()  # 最近一次用户交互时间（ms）
IDLE_MS = 10 * 1000        # 空闲阈值，默认 60s（可调）

#------------------ NTP 时间同步 ------------------
def apply_timezone(dt_tuple, offset):
    """应用时区偏移"""
    secs = time.mktime(dt_tuple)
    secs += offset * 3600
    return time.localtime(secs)
def sync_ntp():
    """同步 NTP 时间"""
    try:
        ntptime.host = "ntp.aliyun.com"
        ntptime.settime()
        print("NTP同步成功")
        # 获取当前 UTC 时间
        utc_time = time.localtime()
        # 转换为北京时间
        local_time = apply_timezone(utc_time, TIMEZONE_OFFSET)
        print("北京时间:", local_time)
        return True
    except Exception as e:
        print("NTP同步失败:", e)
        return False

# ------------------ 确保WiFi已连接 ------------------
def ensure_wifi_connected(max_retries=3, wait_ms=100):
    """
    更强健的 WiFi 连接函数：
    - 如果 wlan 异常，先把 wlan.active(False) 再 active(True) 重新初始化
    - 支持重试
    参数:
        max_retries (int): 最大重试次数，默认为3次
        wait_ms (int): 每次检查连接状态的等待时间(毫秒)，默认为100ms
    返回:
        bool: 连接成功返回True，失败返回False
    """
    # 创建WLAN接口对象，使用 station 模式
    wlan = network.WLAN(network.STA_IF)
    try:
        # 如果模块不 active，先激活
        if not wlan.active():
            wlan.active(True)

        # 若已经连上，直接返回 True
        if wlan.isconnected():
            return True

        # 有时候唤醒后驱动状态奇怪，先重启 iface 再连
        wlan.active(False)
        time.sleep_ms(50)
        wlan.active(True)
        time.sleep_ms(50)

        for attempt in range(max_retries):
            try:
                wlan.connect(WIFI_SSID, WIFI_PASSWORD)
            except Exception as e:
                # 有些固件 connect 本身会抛异常，记录但继续重试
                print("WLAN connect 抛出异常：", e)

            # 等待短时间看是否连接上
            for _ in range(int(5000 / wait_ms)):  # 最多等待 5s（可调整）
                if wlan.isconnected():
                    print("WiFi 已连接:", wlan.ifconfig())
                    return True
                time.sleep_ms(wait_ms)

            print("第 {} 次连接尝试失败，重试...".format(attempt + 1))
            # 每次重试前把 iface 再切一次，增强稳定性
            try:
                wlan.active(False)
                time.sleep_ms(50)
                wlan.active(True)
                time.sleep_ms(50)
            except Exception as e:
                print("重启 WLAN iface 异常：", e)

        print("WiFi 连接失败（重试完毕）")
        return False

    except Exception as e:
        print("ensure_wifi_connected 异常：", e)
        try:
            # 尝试强制恢复
            wlan.active(False)
            time.sleep_ms(100)
            wlan.active(True)
        except:
            pass
        return False

# -------------- 获取书架信息 --------------
def getBookshelf():
    """
    获取书架上的书籍信息
    
    Returns:
        list: 包含书籍信息的字典列表，每个字典代表一本书的详细信息
    """
    global ip, is_fetching  # 声明全局变量，使用IP地址和获取状态标志
    ip = network.WLAN(network.STA_IF).ifconfig()[2]
    is_fetching = True
    url = f"http://{ip}:1122/getBookshelf"
    try:
        http_req = safe_requests_get(url, headers={'Content-Type': 'application/json'}, retries=2)
    except Exception as e:
        print("获取书架失败：", e)
        return []
    try:
        json_data = http_req.json()
        http_req.close()
    except Exception as e:
        print("解析书架 JSON 失败：", e)
        return []

    # ... 原来解析逻辑不变 ...
    books_info = []
    if not json_data or "data" not in json_data:
        return books_info

    for book in json_data["data"]:
        info = {
            "name": book.get("name", ""),
            "coverUrl": book.get("coverUrl", ""),
            "durChapterIndex": book.get("durChapterIndex", 0),
            "durChapterPos": book.get("durChapterPos", 0),
            "durChapterTime": book.get("durChapterTime", 0),
            "durChapterTitle": book.get("durChapterTitle", ""),
            "latestChapterTitle": book.get("latestChapterTitle", ""),
            "author": book.get("author", ""),
            "bookUrl": book.get("bookUrl", "")
        }
        books_info.append(info)

    is_fetching = False
    return books_info

# ======= 对 requests2.get 封装（带重试与异常处理） =======
def safe_requests_get(url, headers=None, retries=2, timeout_retry_ms=500):
    """
    包装 requests2.get，捕获 OSError 并在需要时尝试重新 init wlan 并重试
    返回 requests2 对象或抛出最后的异常
    """
    last_exc = None  # 用于存储最后一次异常
    for i in range(retries + 1):  # 设置重试次数，包括初始尝试
        try:
            # 在每次请求前确保 wlan 状态（防止唤醒后直接请求导致 internal error）
            if not ensure_wifi_connected():  # 检查WiFi连接状态
                # 如果无法连网，直接抛出异常以便上层处理
                raise OSError("WiFi 未连接")
            req = requests2.get(url, headers=headers)  # 执行HTTP请求
            return req
        except OSError as e:  # 捕获网络相关异常
            print("safe_requests_get OSError:", e)  # 打印错误信息
            last_exc = e  # 保存异常
            # 尝试再次复位 wlan 接口后重试
            try:
                wlan = network.WLAN(network.STA_IF)  # 获取WLAN接口
                wlan.active(False)  # 关闭WLAN
                time.sleep_ms(100)  # 等待100毫秒
                wlan.active(True)  # 重新开启WLAN
            except Exception as e2:  # 捕获重置WLAN时的异常
                print("重置 WLAN 失败:", e2)
            time.sleep_ms(timeout_retry_ms)  # 等待一段时间后重试
        except Exception as e:  # 捕获其他异常
            print("safe_requests_get 其他异常:", e)  # 打印错误信息
            last_exc = e  # 保存异常
            time.sleep_ms(timeout_retry_ms)  # 等待一段时间后重试
    # 所有重试失败
    raise last_exc  # 抛出最后一次捕获的异常

#------------------ URL 编码 --------------
def url_quote(s):
    """URL 编码，只保留字母、数字、-_.~"""
    res = []
    for ch in s:
        if ('0' <= ch <= '9') or ('A' <= ch <= 'Z') or ('a' <= ch <= 'z') or ch in "-_.~":
            res.append(ch)
        else:
            for b in ch.encode("utf-8"):
                res.append("%%%02X" % b)
    return "".join(res)

#-------------------保存书籍进度----------------
def saveBookProgress(book, index=None):
    global ip, is_fetching
    is_fetching = True
    ip = network.WLAN(network.STA_IF).ifconfig()[2]
    chapter_index = index if index is not None else book.get('durChapterIndex', 0)

    # 保存阅读进度
    try:
        progress_url = f"http://{ip}:1122/saveBookProgress"
        headers = {
            'Accept': 'application/json, text/plain, */*',
            'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8,en-GB;q=0.7,en-US;q=0.6',
            'Connection': 'keep-alive',
            'Content-Type': 'application/json',
            'Origin': f"http://{ip}:1122",
            'Referer': f"http://{ip}:1122/vue/index.html",
            'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0'
        }

        data = {
            "name": book.get("name", ""),
            "author": book.get("author", ""),
            "durChapterIndex": chapter_index,
            "durChapterPos": 0,
            "durChapterTime": int(time.time() * 1000),  # 当前时间戳（毫秒）
            "durChapterTitle": '阅读器最新进度'
        }

        # MicroPython 风格发送请求
        body = json.dumps(data)
        body_bytes = body.encode('utf-8')
        headers['Content-Length'] = str(len(body_bytes))
        print(progress_url)#临时调试
        print(body_bytes)#临时调试

        response = requests2.post(progress_url, data=body_bytes, headers=headers)
        print(response.json())#临时调试
        
        if getattr(response, "status_code", 0) != 200:
            print("保存阅读进度失败：", getattr(response, "text", None))
        is_fetching = False
        response.close()
    except Exception as e:
        is_fetching = False
        print("保存阅读进度错误：", e)

# ------------------ 获取章节内容 --------------
def get_book_content(book, index=None):
    """获取指定书籍的指定章节内容"""
    global ip, is_fetching
    is_fetching = True
    ip = network.WLAN(network.STA_IF).ifconfig()[2]
    # 章节索引
    chapter_index = index if index is not None else book.get('durChapterIndex', 0)
    print(book)#临时调试

    # 获取章节内容
    try:
        base_url = f"http://{ip}:1122/getBookContent"
        encoded_path = url_quote(book['bookUrl'])
        url = f"{base_url}?url={encoded_path}&index={chapter_index}"

        http_req = safe_requests_get(url, headers={'Content-Type': 'application/json'}, retries=2)
        print(base_url)#临时调试
        try:
            data = http_req.json()
        finally:
            http_req.close()
        is_fetching = False
        return data
    except Exception as e:
        is_fetching = False
        print("get_book_content 错误：", e)
        return {"isSuccess": False, "errorMsg": str(e), "data": ""}

# -------------- 分页参数初始化（新增核心函数）--------------
def init_pagination_metrics1(canvas):
    """
    根据当前 vlw 字体，动态计算：
    - 字体高度
    - 每页最大行数
    """
    global PAGE_TEXT_WIDTH, PAGE_TEXT_HEIGHT
    global FONT_LINE_HEIGHT, MAX_LINES_PER_PAGE

    # ====== 根据UI布局微调的参数 ======
    LEFT_PADDING = 20
    RIGHT_PADDING = 20
    TOP_PADDING = 20
    BOTTOM_PADDING = 20

    SCREEN_WIDTH = 540    # S3 实际屏幕宽度
    SCREEN_HEIGHT = 960   # S3 实际屏幕高度

    # 计算可用文本区域尺寸
    PAGE_TEXT_WIDTH = SCREEN_WIDTH - LEFT_PADDING - RIGHT_PADDING
    PAGE_TEXT_HEIGHT = SCREEN_HEIGHT - TOP_PADDING - BOTTOM_PADDING

    # 获取字体真实高度（兼容不同固件的方法）
    try:
        FONT_LINE_HEIGHT = canvas.fontHeight()
    except:
        FONT_LINE_HEIGHT = canvas.getFontHeight()

    # 计算每页最大行数（包含5px行距）
    MAX_LINES_PER_PAGE = PAGE_TEXT_HEIGHT // (FONT_LINE_HEIGHT + LINE_GAP)

    # 兜底防止行数为0
    if MAX_LINES_PER_PAGE <= 0:
        MAX_LINES_PER_PAGE = 1
    
    # 打印调试信息（可选）
    print(f"分页参数初始化完成：")
    print(f"可用文本宽度: {PAGE_TEXT_WIDTH}px, 可用文本高度: {PAGE_TEXT_HEIGHT}px")
    print(f"字体高度: {FONT_LINE_HEIGHT}px, 行距: {LINE_GAP}px")
    print(f"每页最大行数: {MAX_LINES_PER_PAGE}")

def init_pagination_metrics(canvas):
    global PAGE_TEXT_WIDTH, PAGE_TEXT_HEIGHT
    global FONT_LINE_HEIGHT, MAX_LINES_PER_PAGE, STD_CHAR_WIDTH  # 添加STD_CHAR_WIDTH

    # ====== 根据UI布局微调的参数 ======
    LEFT_PADDING = 20
    RIGHT_PADDING = 20
    TOP_PADDING = 20
    BOTTOM_PADDING = 20

    SCREEN_WIDTH = 540    # S3 实际屏幕宽度
    SCREEN_HEIGHT = 960   # S3 实际屏幕高度

    # 计算可用文本区域尺寸
    PAGE_TEXT_WIDTH = SCREEN_WIDTH - LEFT_PADDING - RIGHT_PADDING
    PAGE_TEXT_HEIGHT = SCREEN_HEIGHT - TOP_PADDING - BOTTOM_PADDING

    # 获取字体真实高度
    try:
        FONT_LINE_HEIGHT = canvas.fontHeight()
    except:
        FONT_LINE_HEIGHT = canvas.getFontHeight()

    # ==== 新增：计算标准字宽 ====
    try:
        STD_CHAR_WIDTH = canvas.textWidth("一")  # 优先取中文字宽
    except:
        try:
            STD_CHAR_WIDTH = canvas.textWidth("W")  # 备用英文字宽
        except:
            STD_CHAR_WIDTH = int(FONT_LINE_HEIGHT * 0.5)  # 终极备用
    
    # 兜底防止为0
    if STD_CHAR_WIDTH <= 0:
        STD_CHAR_WIDTH = 20
    # ===========================

    # 计算每页最大行数（包含5px行距）
    MAX_LINES_PER_PAGE = PAGE_TEXT_HEIGHT // (FONT_LINE_HEIGHT + LINE_GAP)

    # 兜底防止行数为0
    if MAX_LINES_PER_PAGE <= 0:
        MAX_LINES_PER_PAGE = 1
    
    # 打印调试信息（可选）
    print(f"分页参数初始化完成：")
    print(f"可用文本宽度: {PAGE_TEXT_WIDTH}px, 可用文本高度: {PAGE_TEXT_HEIGHT}px")
    print(f"字体高度: {FONT_LINE_HEIGHT}px, 行距: {LINE_GAP}px")
    print(f"每页最大行数: {MAX_LINES_PER_PAGE}")
    print(f"标准字宽: {STD_CHAR_WIDTH}px")

# -------------- 文本切分（基于字体宽度，核心优化）--------------
def split_text_by_rules(text):
    """
    优化文本切分逻辑：基于等宽字符数预估，替代逐字textWidth调用
    """
    global PAGE_TEXT_WIDTH, STD_CHAR_WIDTH
    
    text = text.replace('\r\n', '\n')
    text = text.replace('　', '')  # 去除全角空格，后面统一加
    parts = text.split("\n")

    lines = []
    total_raw_bytes = 0

    # 核心：计算每行可容纳的字符数，兜底防止为0
    chars_per_line = max(1, PAGE_TEXT_WIDTH // STD_CHAR_WIDTH)
    if chars_per_line <= 0:
        chars_per_line = 20  # 终极兜底

    for part in parts:
        if not part:  # 空行直接保留
            lines.append("")
            continue
        
        # 段落首行添加2个全角空格缩进
        part = "　　" + part
        
        # 按字符数切分当前段落（替代逐字width计算）
        while len(part) > 0:
            # 截取当前行字符（不超过每行最大字符数）
            line = part[:chars_per_line]
            lines.append(line)
            # 累计字节数
            total_raw_bytes += len(line.encode("utf-8"))
            # 剩余未切分的文本
            part = part[chars_per_line:]

    return [lines, total_raw_bytes]  # 保持与原函数相同的返回值结构

# -------------- 按页切分（动态行数）--------------
def split_lines_to_pages(lines):
    """按页切分文本行（动态行数，替代固定lines_per_page）"""
    pages = []
    for i in range(0, len(lines), MAX_LINES_PER_PAGE):
        pages.append(lines[i:i + MAX_LINES_PER_PAGE])
    if not pages:
        pages = [[]]
    return pages

# -------------- 缓存并切分某个章节 --------------
def fetch_chapter_pages(book, chapter_index):
    """获取并缓存指定章节的页面内容"""
    global chapter_cache, is_fetching
    if chapter_index in chapter_cache:
        return chapter_cache[chapter_index]

    is_fetching = True  # 开始请求
    pages = None
    try:
        # 添加计时
        t0 = time.ticks_ms()
        
        # 确保 WiFi 连接
        ensure_wifi_connected()
        resp = get_book_content(book, index=chapter_index)
        
        t1 = time.ticks_ms()
        print(f"[性能] 网络请求耗时: {time.ticks_diff(t1, t0)} ms")
        
        if resp and resp.get("isSuccess", False):
            text = resp.get("data", "")
            text = '\n' + text
            lines, _ = split_text_by_rules(text)
            
            t2 = time.ticks_ms()
            print(f"[性能] 分页计算耗时: {time.ticks_diff(t2, t1)} ms")
            
            pages = split_lines_to_pages(lines)
            
            t3 = time.ticks_ms()
            print(f"[性能] 总处理耗时: {time.ticks_diff(t3, t0)} ms")
            
            # 缓存控制
            if len(chapter_cache) >= MAX_CACHE_CHAPTERS:
                oldest = list(chapter_cache.keys())[0]
                del chapter_cache[oldest]
                gc.collect()

            chapter_cache[chapter_index] = pages
        else:
            print(f"fetch_chapter_pages: 章节 {chapter_index} 获取失败")
    except Exception as e:
        print(f"fetch_chapter_pages 异常: {e}")
    finally:
        # **仅在请求完成后才清 is_fetching**
        is_fetching = False

    return pages

# -------------- 绘图工具 --------------
def draw_text_ellipsis(c, x, y, text, max_width):
    """绘制文本，超出最大宽度则截断并添加省略号"""
    if c.textWidth(text) <= max_width:
        c.setCursor(x, y)
        c.print(text)
        return
    show_text = ""
    for ch in text:
        if c.textWidth(show_text + ch + "…") > max_width:
            break
        show_text += ch
    show_text += "…"
    c.setCursor(x, y)
    c.print(show_text)

# -------------- 书架绘制 --------------
def draw_list():
    """
    绘制书籍列表界面
    包括书籍信息显示、分页导航按钮等
    """
    global canvas, book_list, page_index, page_indicator, book_areas, label0
    # 清空画布并设置背景为白色
    canvas.fillScreen(0xeeeeee)
    book_areas = []
    # 设置默认文本大小
    canvas.setTextSize(1)
    # 设置文本颜色为黑色，背景为白色
    canvas.setTextColor(0x000000, 0xeeeeee)

    # 计算当前页显示的书籍范围
    start = page_index * page_size
    end = min(len(book_list), start + page_size)

    # 遍历当前页的书籍并绘制
    for i, idx in enumerate(range(start, end)):
        # 计算每本书的垂直位置
        y = 40 + i * 210
        book = book_list[idx]
        # 定义书籍显示区域
        area = (20, y, 520, y + 190, idx)
        book_areas.append(area)
        # 绘制书名（带省略号）
        canvas.setTextSize(1)
        draw_text_ellipsis(canvas, 20, y, book["name"], 480)
        # 设置较小文本大小绘制作者信息
        canvas.setTextSize(0.8)
        # 绘制作者信息（带省略号）
        draw_text_ellipsis(canvas, 20, y + 50, "作者：" + book['author'], 480)
        # 绘制已读章节信息（带省略号）
        draw_text_ellipsis(canvas, 20, y + 100, "已阅章节：" + book['durChapterTitle'], 480)
        # 绘制最新章节信息（带省略号）
        draw_text_ellipsis(canvas, 20, y + 150, "最新章节：" + book['latestChapterTitle'], 480)
        # 恢复默认文本大小
        canvas.setTextSize(1.2)
        # 绘制分隔线
        line_y = y + 190
        for x in range(20, 520, 20):
            canvas.drawLine(x, line_y, x+10, line_y, 0x7BEF)

    # 绘制底部导航按钮
    canvas.setTextSize(1)
    canvas.setTextColor(0x000000, 0xeeeeee)
    # 刷新按钮
    canvas.drawRect(0, 880, 100, 60, 0x000000)
    canvas.setCursor(18, 890); canvas.print("刷新")
    # 上一页按钮
    canvas.drawRect(100, 880, 170, 60, 0x000000)
    canvas.setCursor(137, 890); canvas.print("上一页")
    # 下一页按钮
    canvas.drawRect(270, 880, 440, 60, 0x000000)
    canvas.setCursor(307, 890); canvas.print("下一页")
    # 关机按钮
    canvas.drawRect(440, 880, 540, 60, 0x000000)
    canvas.setCursor(458, 890); canvas.print("关机")

    # 设置页面标识器
    page_indicator = 'bookshelf'
    # 更新画布
    canvas.push(0, 0)
    label0.setVisible(True)
    # 垃圾回收
    gc.collect()

# -------------- 清空阅读返回书架 --------------
def back_to_bookshelf():
    """
    返回书架界面的函数
    该函数会重置所有与阅读器相关的变量，并触发垃圾回收
    """
    global canvas_0, canvas_1, reader_book, reader_pages, reader_page_index, reader_chapter_index, chapter_cache, current_canvas_id
    # 清空当前阅读的书籍
    reader_book = None
    # 清空页面列表
    reader_pages = []
    # 重置当前页索引为0
    reader_page_index = 0
    # 重置当前章节索引为None
    reader_chapter_index = None
    # 清空章节缓存
    chapter_cache = {}
    # 重置画布索引为初始分配（current=0, next=1, prev=2）
    global prev_canvas_id, current_canvas_id, next_canvas_id
    current_canvas_id = 0
    next_canvas_id = 1
    prev_canvas_id = 2
    # 重置画布内容有效性标记
    global canvas_has_content
    canvas_has_content = [False, False, False]
    # 执行垃圾回收，释放内存
    gc.collect()
    # 设置页面指示器为'bookshelf'，表示当前在书架界面
    page_indicator = 'bookshelf'
    # 重新绘制列表（可能是书架列表）
    #machine.freq(240000000)
    draw_list()

# -------------- 阅读绘制 --------------
def draw_reader_page(page_idx, c=None, display=True, lines_data=None):
    """
    增加 lines_data 参数，允许传入指定内容进行渲染（用于跨章节预渲染）
    """
    global canvas_0, canvas_1, reader_pages, reader_page_index
    if c is None:
        c = canvas_0
    
    c.fillScreen(0xeeeeee)
    c.setTextSize(1)
    c.setTextColor(0x000000, 0xeeeeee)

    # --- 核心修改 ---
    # 如果传入了特定数据，就用传入的；否则用全局变量里的
    if lines_data is not None:
        lines = lines_data
    else:
        lines = reader_pages[page_idx] if 0 <= page_idx < len(reader_pages) else []
    # ----------------
    
    y_start = 30
    line_h = max(16, FONT_LINE_HEIGHT + LINE_GAP)

    for i, line in enumerate(lines):
        print(line)
        # ... (原有的绘制循环代码保持不变) ...
        # 注意保持原来的 draw_x, indent_w 等逻辑
        y = y_start + i * line_h
        draw_x = 30
        draw_width = 500
        if line.startswith("　　"):
            indent_w = c.textWidth("　　")
            draw_x += indent_w
            draw_width -= indent_w
            line = line[2:]
        disp = line.replace("\r\n", "")
        draw_text_ellipsis(c, draw_x, y, disp, draw_width)

    if display:
        c.push(0, 0)
    
    # 标记画布内容有效性
    global canvases, canvas_has_content
    for idx, canvas_obj in enumerate(canvases):
        if c is canvas_obj:
            canvas_has_content[idx] = True
            break
    
    gc.collect()

# ---------- triple buffer helpers ----------
def _get_remaining_canvas_id(a,b):
    for i in range(3):
        if i!=a and i!=b:
            return i
    return 0

def _can_push_next():
    """
    检查next画布是否有有效内容可以推送
    返回: bool - True表示可以推送，False表示需要走fallback路径
    """
    global next_canvas_id, canvas_has_content
    return canvas_has_content[next_canvas_id]

def _push_and_rotate_for_next():
    global prev_canvas_id, current_canvas_id, next_canvas_id, canvases
    try:
        # NOTE: 当章节仅有一页时，next_canvas可能没有语义内容。
        # 必须直接将新章节页渲染到当前画布。
        
        # 确保next画布有有效内容
        if _can_push_next():
            canvases[next_canvas_id].push(0,0)
            # 旋转索引
            new_prev = current_canvas_id
            new_curr = next_canvas_id
            new_next = _get_remaining_canvas_id(new_prev, new_curr)
            prev_canvas_id, current_canvas_id, next_canvas_id = new_prev, new_curr, new_next
        else:
            # 兜底：显示current画布，避免空白
            print("WARN: next画布无有效内容，显示current画布")
            canvases[current_canvas_id].push(0,0)
    except Exception as e:
        print(f"推送next画布失败: {e}")
        # 兜底：显示current画布，避免空白
        canvases[current_canvas_id].push(0,0)

def _push_and_rotate_for_prev():
    global prev_canvas_id, current_canvas_id, next_canvas_id, canvases
    try:
        canvases[prev_canvas_id].push(0,0)
        # 旋转索引
        new_next = current_canvas_id
        new_curr = prev_canvas_id
        new_prev = _get_remaining_canvas_id(new_curr, new_next)
        prev_canvas_id, current_canvas_id, next_canvas_id = new_prev, new_curr, new_next
    except Exception as e:
        print(f"推送prev画布失败: {e}")
        canvases[current_canvas_id].push(0,0)

def jump_to_next_chapter_first_page():
    """
    处理跨章节跳转到下一章第一页
    这是当前章节最后一页翻下一页的特殊情况
    """
    global reader_chapter_index, reader_pages, reader_page_index
    global chapter_cache, reader_book, current_canvas_id
    global prev_canvas_id, next_canvas_id, canvases
    
    # 当前为最后一页，跳到下章节第一页
    next_idx = reader_chapter_index + 1
    pages_next = chapter_cache.get(next_idx) or fetch_chapter_pages(reader_book, next_idx)
    
    if pages_next:
        # 1. 更新全局阅读状态
        reader_chapter_index = next_idx
        reader_pages = pages_next
        reader_page_index = 0
        
        # 2. 主动渲染新章节第0页到current画布并显示（放弃依赖next画布）
        Display.setEpdMode(1)  # 快速刷新模式
        draw_reader_page(
            reader_page_index, 
            c=canvases[current_canvas_id], 
            display=True  # 直接显示当前画布
        )
        Display.setEpdMode(2)  # 恢复正常模式
        
        # 3. 重置三缓冲索引，避免旧索引干扰
        # 重新分配：current保持不变，next/prev重新计算
        # 保持当前画布索引不变，重置其他画布内容状态
        global canvas_has_content
        # 当前画布已有内容
        canvas_has_content[current_canvas_id] = True
        # 重置其他画布内容状态
        for idx in range(3):
            if idx != current_canvas_id:
                canvas_has_content[idx] = False
        
        # 4. 预绘新章节下一页（如果有）到next画布
        if len(reader_pages) > 1:
            draw_reader_page(1, c=canvases[next_canvas_id], display=False)
        else:
            # 如果新章节也只有一页，则预绘下一章第0页（如果已缓存）
            next_next_idx = reader_chapter_index + 1
            if next_next_idx in chapter_cache:
                next_next_pages = chapter_cache[next_next_idx]
                if next_next_pages and len(next_next_pages) > 0:
                    draw_reader_page(
                        0, 
                        c=canvases[next_canvas_id], 
                        display=False, 
                        lines_data=next_next_pages[0]
                    )
        
        # 5. 预绘上一章最后一页到prev画布（应对回翻）
        prev_chap_idx = reader_chapter_index - 1
        if prev_chap_idx >= 0 and prev_chap_idx in chapter_cache:
            lastpage_prev = len(chapter_cache[prev_chap_idx]) - 1
            if lastpage_prev >= 0:
                draw_reader_page(
                    lastpage_prev, 
                    c=canvases[prev_canvas_id], 
                    display=False, 
                    lines_data=chapter_cache[prev_chap_idx][lastpage_prev]
                )
        
        # 触发预取下下章
        _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
        return True
    return False

# -------------- 进入阅读 --------------
def enter_reader_with_book(book):
    # 声明全局变量，用于在函数内修改全局作用域的变量
    global reader_pages, reader_page_index, canvas_0, canvas_1, reader_book, page_indicator, reader_chapter_index, chapter_cache, current_canvas_id
    # 设置当前阅读的书籍
    reader_book = book
    # 初始章节索引以 book['durChapterIndex'] 为准，如果不存在则默认为0
    reader_chapter_index = int(book.get('durChapterIndex', 0))
    chapter_cache = {}  # 清空缓存（也可以保留，根据需求）
    pages = fetch_chapter_pages(book, reader_chapter_index)
    if pages is None:
        print("进入阅读失败，无法获取初始章节")
        return False
    reader_pages = pages
    reader_page_index = 0
    page_indicator = 'reader'
    current_canvas_id = 0  # 初始使用 canvas_0
    
    # 重置画布内容有效性标记
    global canvas_has_content
    canvas_has_content = [False, False, False]
    
    # 绘制当前页并显示（使用三缓冲的 current 画布）
    draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
    
    # 后台预绘下一页到 next 画布
    if reader_page_index + 1 < len(reader_pages):
        draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
    else:
        # 修复：单页章节时，优先预绘下一章第0页（如果已缓存）
        next_idx = reader_chapter_index + 1
        if next_idx in chapter_cache:
            next_chap_pages = chapter_cache[next_idx]
            if next_chap_pages and len(next_chap_pages) > 0:
                draw_reader_page(
                    0, 
                    c=canvases[next_canvas_id], 
                    display=False, 
                    lines_data=next_chap_pages[0]
                )
        else:
            # 原逻辑：预绘上一章最后页到prev画布
            prev_idx = reader_chapter_index - 1
            if prev_idx >= 0 and prev_idx in chapter_cache:
                lastpage = len(chapter_cache[prev_idx]) - 1
                if lastpage >= 0:
                    draw_reader_page(
                        lastpage, 
                        c=canvases[prev_canvas_id], 
                        display=False, 
                        lines_data=chapter_cache[prev_idx][lastpage]
                    )

    # 预取下一章（若存在）
    _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
    return True

# -------------- 预取逻辑 --------------
def _prefetch_next_if_needed(book, chapter_index, pages, page_idx):
    """
    如果当前页是倒数第二页，预取 chapter_index + 1
    另外，如果当前页是第一页，也尝试预取 chapter_index - 1（为向上翻做准备）
    参数:
        book: 当前书籍对象
        chapter_index: 当前章节索引
        pages: 当前章节的页面列表
        page_idx: 当前页面的索引
    """
    # 预取下一章：当用户接近当前章节的末尾时
    if page_idx >= max(0, len(pages) - 2):
        nxt = chapter_index + 1
        if nxt not in chapter_cache: 
            #machine.freq(240000000)
            saveBookProgress(book, nxt)
            fetch_chapter_pages(book, nxt)
    # 预取上一章（当处于第一页附近）
    '''
    if page_idx <= 0:
        prev = chapter_index - 1
        if prev >= 0 and prev not in chapter_cache:
            #machine.freq(240000000)
            fetch_chapter_pages(book, prev)
    '''
    #Power.lightSleep(0, True)

# -------------- 触摸：点选矩形坐标处理 --------------
def check_touch_in_area(x1, y1, x2, y2):
    tx = M5.Touch.getX()
    ty = M5.Touch.getY()
    if tx > 0 and ty > 0:
        return (x1 <= tx <= x2) and (y1 <= ty <= y2)
    return False

def check_touch_point_in_rect(px, py, rect):
    x1, y1, x2, y2 = rect
    return (x1 <= px <= x2) and (y1 <= py <= y2)

def title_update():
    global last_title_update, label0
    t = time.gmtime()
    title_0 = str((Power.getBatteryLevel()))+"%"
    label0.setText(title_0)
    last_title_update = time.ticks_ms()

def reader_turn_prev_page(current_time):
    global reader_page_index, reader_chapter_index, reader_pages

    last_interaction_ts = current_time

    # --- 当前章节内 ---
    if reader_page_index > 0:
        reader_page_index -= 1
        _push_and_rotate_for_prev()

        # 预渲染上一页完成后，对应的“下一页”
        if reader_page_index + 1 < len(reader_pages):
            draw_reader_page(
                reader_page_index + 1,
                c=canvases[next_canvas_id],
                display=False
            )

        _prefetch_next_if_needed(
            reader_book, reader_chapter_index,
            reader_pages, reader_page_index
        )
        return True

    # --- 跨章节：上一章最后一页 ---
    prev_idx = reader_chapter_index - 1
    if prev_idx < 0:
        return False

    pages_prev = chapter_cache.get(prev_idx) or fetch_chapter_pages(reader_book, prev_idx)
    if not pages_prev:
        return False

    reader_chapter_index = prev_idx
    reader_pages = pages_prev
    reader_page_index = max(0, len(reader_pages) - 1)

    Display.setEpdMode(1)
    draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
    Display.setEpdMode(2)

    # 预渲染上一章的倒数第二页
    if reader_page_index - 1 >= 0:
        draw_reader_page(
            reader_page_index - 1,
            c=canvases[prev_canvas_id],
            display=False
        )

    return True

def reader_turn_next_page(current_time):
    global reader_page_index, reader_chapter_index, reader_pages

    last_interaction_ts = current_time

    # --- 当前章节内 ---
    if reader_page_index < len(reader_pages) - 1:
        reader_page_index += 1
        _push_and_rotate_for_next()

        # 预渲染翻页后的下一页
        if reader_page_index + 1 < len(reader_pages):
            draw_reader_page(
                reader_page_index + 1,
                c=canvases[next_canvas_id],
                display=False
            )
        else:
            # 章节末尾，预渲染下一章第 0 页
            next_idx = reader_chapter_index + 1
            if next_idx in chapter_cache:
                next_pages = chapter_cache[next_idx]
                if next_pages:
                    draw_reader_page(
                        0,
                        c=canvases[next_canvas_id],
                        display=False,
                        lines_data=next_pages[0]
                    )

        _prefetch_next_if_needed(
            reader_book, reader_chapter_index,
            reader_pages, reader_page_index
        )
        return True

    # --- 跨章节 ---
    jump_to_next_chapter_first_page()
    return True

def handle_reader_touch(px, py, current_time):
    # 返回书架
    if check_touch_in_area(0, 0, 100, 100):
        title_update()
        book_list = getBookshelf()
        back_to_bookshelf()
        return False

    # 强制刷新当前页
    if check_touch_in_area(0, 860, 100, 960):
        if canvas_has_content[current_canvas_id]:
            Display.setEpdMode(1)
            canvases[current_canvas_id].push(0, 0)
            Display.setEpdMode(2)
        else:
            Display.setEpdMode(1)
            draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
            Display.setEpdMode(2)
        return False

    # 上一页
    if check_touch_point_in_rect(px, py, touch_zones['prev']):
        return reader_turn_prev_page(current_time)

    # 下一页
    if check_touch_point_in_rect(px, py, touch_zones['next']):
        return reader_turn_next_page(current_time)

    return False


# -------------- 初始化 --------------
def setup():
    # 声明全局变量，以便在整个程序中使用
    global canvas, book_list, page_index, canvas_0, canvas_1, label0, last_title_update
    # 初始化M5设备
    M5.begin()
    # 设置屏幕背景颜色为浅灰色
    Widgets.fillScreen(0xeeeeee)
    # 设置电子墨水屏的显示模式
    Display.setEpdMode(2)
    t = time.gmtime()
    title_0 = str((Power.getBatteryLevel()))+"%"
    label0 = Widgets.Label(title_0, 0, 5, 1.0, 0x000000, 0xeeeeee, Widgets.FONTS.DejaVu24)
    sdcard.SDCard(slot=2, width=1, sck=14, miso=13, mosi=12, cs=4, freq=20000000)
    last_title_update = time.ticks_ms()
    # 创建一个新的画布，尺寸为540x980，颜色深度为8位，启用双缓冲
    canvas = M5.Lcd.newCanvas(540, 980, 8, True)
    # 设置画布使用的字体
    #canvas.setFont("/flash/res/font/LXGqingxiihei25.vlw")
    #canvas.setFont("/sd/res/font/xiawuwenkai32-2025-09-12.vlw")
    canvas.setFont("/sd/res/font/HYShuFang-95S.vlw")
    
    # ========== 新增：初始化分页参数 ==========
    init_pagination_metrics(canvas)
    
    # 新建阅读界面画布
    canvas_0 = M5.Lcd.newCanvas(540, 980, 8, True)
    #canvas_0.setFont("/flash/res/font/LXGqingxiihei25.vlw")
    #canvas_0.setFont("/sd/res/font/xiawuwenkai32-2025-09-12.vlw")
    canvas_0.setFont("/sd/res/font/HYShuFang-95S.vlw")
    # 新增第二个阅读画布（双缓冲用）
    canvas_1 = M5.Lcd.newCanvas(540, 980, 8, True)
    canvas_1.setFont("/sd/res/font/HYShuFang-95S.vlw")
    # 新增第三个画布用于三缓冲
    canvas_2 = M5.Lcd.newCanvas(540, 980, 8, True)
    canvas_2.setFont("/sd/res/font/HYShuFang-95S.vlw")
    # 填充 canvases 列表并初始化索引
    canvases[0] = canvas_0
    canvases[1] = canvas_1
    canvases[2] = canvas_2
    # 初始分配：current=0, next=1, prev=2
    global prev_canvas_id, current_canvas_id, next_canvas_id
    prev_canvas_id = 2
    current_canvas_id = 0
    next_canvas_id = 1
    # 初始化画布内容有效性标记
    global canvas_has_content
    canvas_has_content = [False, False, False]

    ensure_wifi_connected()
    sync_ntp()
    # 获取书架数据
    book_list = getBookshelf()
    # 初始化页码索引为0
    page_index = 0
    # 绘制列表界面
    draw_list()
    time.sleep_ms(500)

# -------------- 主循环 --------------
def loop():
    """
    主循环函数，处理设备的主要交互逻辑，包括硬件按键和触摸事件，
    以及管理阅读器和书架之间的切换，同时处理低功耗模式
    """
    global page_index, book_list, page_indicator, last_touch_pos, is_touched, last_touch_time, last_title_update
    global reader_page_index, reader_pages, canvas_0, canvas_1, reader_book, reader_chapter_index, chapter_cache, current_canvas_id
    global last_interaction_ts, is_fetching

    M5.update()  # 更新M5设备状态

    # 硬件按键在不同页面的含义
    if page_indicator == 'bookshelf':
        current_time = time.ticks_ms()
        if time.ticks_diff(current_time, last_title_update) >= 60000:  # 60秒
            title_update()
        if BtnB.wasClicked():  # 刷新书架
            book_list = getBookshelf()
            page_index = 0
            draw_list()
        if BtnA.wasClicked():  # 上一页（书架）
            if page_index > 0:
                page_index -= 1
                draw_list()
        if BtnC.wasClicked():  # 下一页（书架）
            max_page = (len(book_list) - 1) // page_size
            if page_index < max_page:
                page_index += 1
                draw_list()

    elif page_indicator == 'reader':
        # 阅读器按键映射： A 上一页， C 下一页， B 返回书架
        if BtnA.wasClicked():  # 上一页键
            last_interaction_ts = time.ticks_ms()
            if reader_page_index > 0:
                reader_page_index -= 1
                # 使用三缓冲：显示 prev 画布并旋转索引
                _push_and_rotate_for_prev()
                # 后台预绘 next（也就是翻到的下一页）到 next_canvas_id
                if reader_page_index + 1 < len(reader_pages):
                    draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
                _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
            else:
                # 在第一页，尝试获取上一章并显示其最后一页
                prev_idx = reader_chapter_index - 1
                if prev_idx >= 0:
                    pages_prev = chapter_cache.get(prev_idx) or fetch_chapter_pages(reader_book, prev_idx)
                    if pages_prev:
                        # 切换到上一章
                        reader_chapter_index = prev_idx
                        reader_pages = pages_prev
                        reader_page_index = max(0, len(reader_pages) - 1)
                        # 显示当前（渲染到 current 并显示）
                        Display.setEpdMode(1)
                        draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
                        Display.setEpdMode(2)
                        # 后台预绘上一章的倒数第二页到 prev 以便无感回翻
                        if reader_page_index - 1 >= 0:
                            draw_reader_page(reader_page_index - 1, c=canvases[prev_canvas_id], display=False)
                        _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
        if BtnC.wasClicked():  # 下一页键
            last_interaction_ts = time.ticks_ms()
            
            # --- 第一层判断：当前章节内是否还有下一页？ ---
            if reader_page_index < len(reader_pages) - 1:
                # 动作：页码 +1
                reader_page_index += 1
                
                # 动作：推送当前画面（切换 Canvas）
                # 使用三缓冲：显示 next 画布并旋转索引
                _push_and_rotate_for_next()

                # --- 第二层判断（预渲染）：翻页后，再后面还有页吗？ ---
                if reader_page_index + 1 < len(reader_pages):
                    # 情况A：当前章还有更后面的页，预绘它
                    # 预渲染翻页后的下一页到 next canvas
                    draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
                else:
                    # 情况B：刚翻到了本章最后一页，预绘下一章第0页
                    next_idx = reader_chapter_index + 1
                    # 检查缓存里有没有下一章
                    if next_idx in chapter_cache:
                        next_chap_pages = chapter_cache[next_idx]
                        if next_chap_pages and len(next_chap_pages) > 0:
                            # 确定预渲染的目标 Canvas（背面那个）
                            target_c = canvases[next_canvas_id]
                            draw_reader_page(0, c=target_c, display=False, lines_data=next_chap_pages[0])
                            print("跨章节预渲染完成: Chap", next_idx)

                _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)

            # --- 第一层判断的 Else：当前已经是最后一页，需要跨章节跳转 ---
            else:
                # 调用专门的跨章节跳转函数
                jump_to_next_chapter_first_page()
        if BtnB.wasClicked():
            # 返回书架
            title_update()
            book_list = getBookshelf()
            back_to_bookshelf()

    # 触摸防抖处理（通用）
    touch_count = M5.Touch.getCount()
    current_time = time.ticks_ms()

    if touch_count > 0:
        x, y = M5.Touch.getX(), M5.Touch.getY()
        print(x, y)
        if (not is_touched) and time.ticks_diff(current_time, last_touch_time) > debounce_ms:
            if (x, y) != last_touch_pos:
                # 每次有效触摸都更新交互时间，避免刚触摸就睡
                last_interaction_ts = current_time

                if page_indicator == 'bookshelf':
                    # 底部按钮判定（刷新/上一页/下一页）
                    if check_touch_in_area(0, 880, 100, 940):
                        book_list = getBookshelf()
                        page_index = 0
                        draw_list()
                    elif check_touch_in_area(100, 880, 270, 940):
                        if page_index > 0:
                            page_index -= 1
                            draw_list()
                    elif check_touch_in_area(270, 880, 440, 940):
                        max_page = (len(book_list) - 1) // page_size
                        if page_index < max_page:
                            page_index += 1
                            draw_list()
                    elif check_touch_in_area(440, 880, 540, 940):
                        M5.Lcd.clear(0x000000)
                        time.sleep_ms(400)
                        M5.Lcd.clear(0xffffff)
                        label1 = Widgets.Label("Power off", 226, 281, 1.0, 0x000000, 0xffffff, Widgets.FONTS.DejaVu18)
                        M5.update()
                        time.sleep(1)
                        Power.setLed(0)
                        time.sleep(1)
                        Power.deepSleep(0, True)
                        Power.powerOff() #断电
                    else:
                        # 检查点击是否落在书本区域
                        for (x1, y1, x2, y2, idx) in book_areas:
                            if x1 <= x <= x2 and y1 <= y <= y2:
                                print("点击书籍：", book_list[idx]["name"])
                                #mem_report()
                                last_interaction_ts = current_time   # 再次确保
                                ok = enter_reader_with_book(book_list[idx])
                                if not ok:
                                    print("进入阅读失败")
                                break

                elif page_indicator == 'reader':
                    page_changed = handle_reader_touch(x, y, current_time)
                    if page_changed:
                        reader_page_changed_this_frame = True
                last_touch_pos = (x, y)
            last_touch_time = current_time
        is_touched = True
    else:
        is_touched = False
    # ----------------- 空闲判断（放在 loop() 的末尾） -----------------
    now = time.ticks_ms()
    # 只在阅读页才自动睡（如果需要，也可以允许在书架页睡）
    can_sleep = (page_indicator == 'reader')
    # 无未完成的网络任务
    can_sleep = can_sleep and (not is_fetching)
    # 当前没有触摸
    can_sleep = can_sleep and (not is_touched)
    # 空闲超过阈值
    can_sleep = can_sleep and (time.ticks_diff(now, last_interaction_ts) > IDLE_MS)

    # **新增：确保已加载内容**
    can_sleep = can_sleep and (reader_pages is not None and len(reader_pages) > 0)

    if can_sleep:
        print("进入低功耗睡眠，等待触摸唤醒...")
        gc.collect()
        # 调用 lightSleep：0 表示无限期，True 表示允许触摸唤醒（你的固件写法）
        try:
            M5.Power.lightSleep(0, True)
            #print("papers3 禁止休眠，请手动进入休眠")
        except Exception as e:
            print("lightSleep 调用失败：", e)
        # 唤醒后立即刷新状态
        print("已唤醒，恢复运行")
        # 唤醒后可能需要重连 WiFi（视固件实现而定）
        ensure_wifi_connected()
        # 重新绘制当前页面，确保屏幕显示正常
        '''
        if page_indicator == 'reader' and any(canvases):
            # 重新绘制当前页到激活的画布
            current_time = time.ticks_ms()
            print(str(M5.Touch.getTouchPointRaw()))
            x, y = M5.Touch.getX(), M5.Touch.getY()
            print(x, y)
            page_changed = handle_reader_touch(x, y, current_time)
            if page_changed:
                reader_page_changed_this_frame = True
        '''
        # 更新 last_interaction_ts 为唤醒时刻，避免马上再次睡
        last_interaction_ts = time.ticks_ms()

    #time.sleep_ms(20)

# -------------- 入口 --------------
if __name__ == '__main__':
    try:
        setup()
        while True:
            loop()
    except (Exception, KeyboardInterrupt) as e:
        try:
            from utility import print_error_msg
            print_error_msg(e)
        except ImportError:
            print("please update to latest firmware")