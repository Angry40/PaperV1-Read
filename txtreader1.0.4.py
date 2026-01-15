# 修改为本地三层级渲染和 sd 卡字体调用
# 适配 M5Paper / S3 离线阅读

import os, sys, gc
import M5
from M5 import *
import json
import time
import machine
from hardware import sdcard

# ----------- 全局配置 -----------
# 字体路径 (请确保SD卡中有此文件)
FONT_PATH = "/sd/res/font/HYShuFang-95S.vlw"
# 书籍存放目录
BOOK_DIR = b"/sd/res/book"
# 配置/书签存放目录
CONFIG_DIR = "/sd/res/config"

# ----------- 临时内存监测 -----------
def mem_report(tag=""):
    try:
        free = gc.mem_free()
        alloc = gc.mem_alloc()
        # print("[MEM]", tag, "free=", free, "alloc=", alloc)
    except Exception as e:
        print("[MEM] report fail:", e)

# 全局变量
canvas = None     # 书架用 canvas
canvas_0 = None   # 阅读用 canvas A
canvas_1 = None   # 阅读用 canvas B
canvas_2 = None   # 阅读用 canvas C
prev_canvas_id = 2
current_canvas_id = 0
next_canvas_id = 1
canvases = [None, None, None]  # to be filled in setup

page_indicator = None # 'bookshelf' or 'reader'

# 触摸防抖相关
last_touch_time = 0 
is_touched = False 
debounce_ms = 200  
last_touch_pos = (-1, -1)    

# 书架相关变量
last_title_update = 0  
book_list = [] 
book_areas = [] 
page_index = 0        
page_size = 4         

# 阅读器动态分页参数
STD_CHAR_WIDTH = 0
PAGE_TEXT_WIDTH = 0     
PAGE_TEXT_HEIGHT = 0    
FONT_LINE_HEIGHT = 0    
LINE_GAP = 5            
MAX_LINES_PER_PAGE = 0  
touch_zones = {'prev': (0, 0, 540, 320), 'next': (0, 320, 540, 960)}    

# 阅读缓存
reader_pages = []    
reader_page_index = 0    
reader_book = None    
reader_chapter_index = None  
chapter_cache = {}    
MAX_CACHE_CHAPTERS = 3  
is_fetching = False         
last_interaction_ts = time.ticks_ms()  
IDLE_MS = 60 * 1000        # 空闲 60s 关机或休眠

# ------------------ 辅助工具: 目录检查与创建 ------------------
def check_dirs():
    """确保必要的目录存在"""
    try:
        try:
            os.mkdir("/sd/res")
        except: pass
        try:
            os.mkdir(BOOK_DIR)
        except: pass
        try:
            os.mkdir(CONFIG_DIR)
        except: pass
    except Exception as e:
        print("目录检查错误:", e)

# gbk_decode.py
_cache = {}  # 缓存已加载的分块模块

def _get_map(hi):
    """
    按首字节 hi 加载对应的分块模块 tXX.mpy
    """
    if hi not in _cache:
        mod = __import__('gbk.t%02X' % hi, None, None, ('MAP',))
        _cache[hi] = mod.MAP
    return _cache[hi]
# ------------------ 手搓 gbk 解码 ------------------
def gbk_to_unicode(data):
    """
    将 GBK 编码的 bytes 或 bytearray 解码为 Unicode 字符串
    """
    res = []
    i = 0
    n = len(data)

    while i < n:
        b = data[i]
        if b < 0x80:  # ASCII 单字节
            res.append(chr(b))
            i += 1
        else:
            if i + 1 >= n:  # 尾部不完整双字节
                res.append('?')
                break
            code = (b << 8) | data[i + 1]
            try:
                uni = _get_map(b).get(code)
                res.append(chr(uni) if uni else '?')
            except Exception:
                res.append('?')
            i += 2

    return ''.join(res)

# ------------------ 本地书签/进度管理 ------------------
def load_progress_local(book_filename_bytes):
    """
    读取本地 JSON 格式的 .ini 配置文件
    book_filename_bytes: bytes
    """
    config_path = CONFIG_DIR.encode() + b'/' + book_filename_bytes + b'.ini'
    try:
        # 检查文件是否存在
        try:
            os.stat(config_path)
        except:
            return None  # 文件不存在

        with open(config_path, "r") as f:
            data = json.load(f)
            return data
    except Exception as e:
        print(f"读取进度失败 {book_filename_bytes}: {e}")
        return None


def saveBookProgress(book, index=None):
    """
    保存阅读进度到 SD 卡
    book['fileName_bytes'] 必须是 bytes
    """
    global is_fetching
    is_fetching = True
    chapter_index = index if index is not None else book.get('durChapterIndex', 0)

    # 构造要保存的数据
    data = {
        "name": book.get("name", ""),
        "author": book.get("author", ""),
        "durChapterIndex": chapter_index,
        "durChapterPos": 0,
        "durChapterTime": int(time.time() * 1000),
        "durChapterTitle": book.get("durChapterTitle", f"第{chapter_index}章"),
        "latestChapterTitle": book.get("latestChapterTitle", "")
    }

    # 文件名 (bytes)
    book_filename_bytes = book.get("fileName_bytes", b"unknown")
    config_path = CONFIG_DIR.encode() + b'/' + book_filename_bytes + b'.ini'

    try:
        with open(config_path, "w") as f:
            json.dump(data, f)
        print(f"进度已保存: {book_filename_bytes} -> 章 {chapter_index}")
    except Exception as e:
        print(f"保存进度失败: {e}")

    is_fetching = False


# ------------------ 核心逻辑: 本地 idx 解析与内容读取 ------------------
def parse_idx_line(line):
    """
    解析 idx 行: #1#, #第1章#, #666#, #0.00#,
    返回: (chapter_num, title, offset)
    """
    try:
        parts = line.strip().split(',')
        if len(parts) < 3:
            return None
        
        # 去除 # 号
        c_num_str = parts[0].strip().replace('#', '')
        c_title = parts[1].strip().replace('#', '')
        c_offset_str = parts[2].strip().replace('#', '')
        
        return int(c_num_str), c_title, int(c_offset_str)
    except:
        return None

def get_chapter_offset_len(book_path, target_chapter_idx):
    """
    读取 .idx 文件，查找目标章节的 (开始偏移量, 长度, 标题)
    逻辑：找到 target_idx 的 offset，再读取下一行得到 next_offset，
          长度 = next_offset - curr_offset
    """
    txt_path = book_path
    idx_path = book_path[:-4] + b'.idx'
    print(idx_path)
    print(txt_path)
    
    start_offset = 0
    length = 0
    title = ""
    
    found_curr = False
    curr_offset = 0
    
    try:
        file_size = os.stat(txt_path)[6] # 获取 txt 文件总大小
        
        with open(idx_path, 'r') as f:
            # 简单遍历 idx 文件 (如果文件很大，这种方式也还能接受，因为只是读几十KB)
            # idx 文件格式通常按顺序排列
            for line in f:
                info = parse_idx_line(line)
                if not info: continue
                
                idx, t, off = info
                
                if found_curr:
                    # 这是下一章，用来计算长度
                    length = off - curr_offset
                    return curr_offset, length, title
                
                if idx == target_chapter_idx:
                    curr_offset = off
                    title = t
                    found_curr = True
            
            # 如果循环结束了且 found_curr 为 True，说明是最后一章
            if found_curr:
                length = file_size - curr_offset
                return curr_offset, length, title
                
    except Exception as e:
        print(f"读取 idx 失败: {e}")
        return 0, 0, "Error"
        
    return 0, 0, "Not Found" # 未找到章节

def get_book_content(book, index=None):
    """
    从本地 TXT 读取指定章节内容
    """
    global is_fetching
    is_fetching = True
    
    chapter_index = index if index is not None else book.get('durChapterIndex', 0)
    book_path = BOOK_DIR + b'/' + book.get('fileName_bytes') + b'.txt'
    
    print(f"正在读取文件: {book_path}, 章节: {chapter_index}")
    
    try:
        # 1. 获取偏移量和长度
        offset, length, title = get_chapter_offset_len(book_path, chapter_index)
        
        if length <= 0:
             is_fetching = False
             return {"isSuccess": False, "errorMsg": "章节不存在或长度为0", "data": ""}
        
        # 2. 读取内容
        content = ""
        with open(book_path, 'rb') as f:
            f.seek(offset)
            # 安全读取：分块读取防止内存爆
            # 但这里我们需要返回完整字符串给分页函数，
            # 假设单章内容不超过 MicroPython 堆内存 (通常单章 10k-30k 左右是安全的)
            data_bytes = f.read(length)
            try:
                content = data_bytes.decode('utf-8')
            except:
                # 尝试 GBK 兼容? MicroPython 默认通常只支持 UTF-8
                # 如果是乱码，说明 txt 编码不对
                content = "[编码错误] 请将 TXT 转换为 UTF-8 格式"

        # 更新书名信息 (可选)
        book['durChapterTitle'] = title
        
        is_fetching = False
        return {"isSuccess": True, "data": content}
        
    except Exception as e:
        is_fetching = False
        print("本地读取错误：", e)
        return {"isSuccess": False, "errorMsg": str(e), "data": ""}

# -------------- 获取书架信息 (本地扫描) --------------
def getBookshelf():
    """
    扫描 /sd/res/book 下的 txt 文件，并结合 config 生成书架列表
    """
    global is_fetching
    is_fetching = True
    books_info = []
    
    # 修复点1：try 块正确缩进（如果需要启用，取消注释即可）
    # try:
    files = os.listdir(BOOK_DIR)
    print(files)
    txt_files = [f for f in files if f.lower().endswith('.txt')]
    
    for txt_file in txt_files:
        print(txt_file)
        book_name_bytes = txt_file[:-4]
        file_name_no_ext = gbk_to_unicode(txt_file[:-4])
        print(file_name_no_ext)
        idx_file = txt_file[:-4] + b".idx"
        
        # 检查是否存在对应的 idx 文件
        if idx_file not in files:
            print(idx_file)
            print(f"跳过 {txt_file}，未找到对应的 .idx")
            continue
            
        # 基础信息
        info = {
            "fileName_bytes": book_name_bytes, # 用于查找文件的关键key
            "fileName": file_name_no_ext, # 用于查找文件的关键key
            "name": file_name_no_ext,     # 显示名
            "coverUrl": "",
            "durChapterIndex": 1,         # 默认第1章
            "durChapterPos": 0,
            "durChapterTime": 0,
            "durChapterTitle": "未读",
            "latestChapterTitle": "本地书籍",
            "author": "未知",
            "bookUrl": txt_file           # 兼容旧字段
        }
        
        # 读取本地进度
        progress = load_progress_local(book_name_bytes)
        if progress:
            info.update(progress) # 用保存的进度覆盖默认值
            
        books_info.append(info)
    
    # 修复点2：except 块正确缩进（和 try 匹配，如需启用取消注释）
    # except Exception as e:
    #     print("扫描书架失败：", e)
    
    is_fetching = False
    print(books_info)
    return books_info

# -------------- 分页参数初始化 --------------
def init_pagination_metrics(canvas):
    global PAGE_TEXT_WIDTH, PAGE_TEXT_HEIGHT
    global FONT_LINE_HEIGHT, MAX_LINES_PER_PAGE, STD_CHAR_WIDTH

    # UI布局参数
    LEFT_PADDING = 20
    RIGHT_PADDING = 20
    TOP_PADDING = 20
    BOTTOM_PADDING = 20
    SCREEN_WIDTH = 540    
    SCREEN_HEIGHT = 960   

    PAGE_TEXT_WIDTH = SCREEN_WIDTH - LEFT_PADDING - RIGHT_PADDING
    PAGE_TEXT_HEIGHT = SCREEN_HEIGHT - TOP_PADDING - BOTTOM_PADDING

    try:
        FONT_LINE_HEIGHT = canvas.fontHeight()
    except:
        FONT_LINE_HEIGHT = canvas.getFontHeight()

    # --- 新增：计算标准字宽 ---
    # 优先取中文字宽，如果没有则取 'W'，再没有取高度的一半
    try:
        STD_CHAR_WIDTH = canvas.textWidth("一")
    except:
        try:
            STD_CHAR_WIDTH = canvas.textWidth("W")
        except:
            STD_CHAR_WIDTH = int(FONT_LINE_HEIGHT * 0.5)
       
    # 兜底防止为0
    if STD_CHAR_WIDTH <= 0: STD_CHAR_WIDTH = 20
    # ------------------------

    MAX_LINES_PER_PAGE = PAGE_TEXT_HEIGHT // (FONT_LINE_HEIGHT + LINE_GAP)
    if MAX_LINES_PER_PAGE <= 0:
        MAX_LINES_PER_PAGE = 1
    
    print(f"初始化完成: 页面宽{PAGE_TEXT_WIDTH}, 字高{FONT_LINE_HEIGHT}, 标准字宽{STD_CHAR_WIDTH}")

# -------------- 文本切分 (优化版) --------------
def split_text_by_rules(text):
    """
    优化文本切分逻辑：基于等宽字符数预估，替代逐字textWidth调用
    保持和原函数一致的返回值：[lines, total_raw_bytes]
    """
    global PAGE_TEXT_WIDTH, STD_CHAR_WIDTH, canvas  # 确保canvas可访问（若需要）
    # 预处理文本：和原逻辑完全一致
    text = text.replace('\r\n', '\n')
    text = text.replace('　', '') # 去除全角空格，后面统一加
    parts = text.split("\n")

    lines = []
    total_raw_bytes = 0

    # 核心：计算每行可容纳的字符数，兜底防止为0
    chars_per_line = max(1, PAGE_TEXT_WIDTH // STD_CHAR_WIDTH)
    if chars_per_line <= 0:
        chars_per_line = 20  # 终极兜底

    for part in parts:
        if not part:  # 空行直接保留（和原逻辑一致）
            lines.append("")
            continue
        
        # 段落首行添加2个全角空格缩进（和原逻辑一致）
        part = "　　" + part
        
        # 按字符数切分当前段落（替代逐字width计算）
        while len(part) > 0:
            # 截取当前行字符（不超过每行最大字符数）
            line = part[:chars_per_line]
            lines.append(line)
            # 累计字节数（和原逻辑一致）
            total_raw_bytes += len(line.encode("utf-8"))
            # 剩余未切分的文本
            part = part[chars_per_line:]

    return [lines, total_raw_bytes]  # 严格匹配原返回结构

def split_lines_to_pages(lines):
    pages = []
    for i in range(0, len(lines), MAX_LINES_PER_PAGE):
        pages.append(lines[i:i + MAX_LINES_PER_PAGE])
    if not pages:
        pages = [[]]
    return pages

# -------------- 缓存并切分章节 --------------
def fetch_chapter_pages(book, chapter_index):
    global chapter_cache, is_fetching
    
    # 转换为 int 以防万一
    try:
        chapter_index = int(chapter_index)
    except:
        return None

    # 原逻辑：缓存只存pages，不是元组
    if chapter_index in chapter_cache:
        return chapter_cache[chapter_index]

    is_fetching = True
    pages = None
    try:
        t0 = time.ticks_ms() # 计时开始
        
        # 1. 读取文件
        resp = get_book_content(book, index=chapter_index)
        t1 = time.ticks_ms() 
        print(f"[性能分析] 读取文件耗时: {time.ticks_diff(t1, t0)} ms")

        if resp and resp.get("isSuccess", False):
            text = resp.get("data", "")
            if not text.startswith('\n'):
                text = '\n' + text
            
            # 2. 文本排版 (优化后耗时大幅降低)
            lines, _ = split_text_by_rules(text)
            t2 = time.ticks_ms()
            print(f"[性能分析] 排版计算耗时: {time.ticks_diff(t2, t1)} ms")

            # 3. 分页
            pages = split_lines_to_pages(lines)
            t3 = time.ticks_ms()

            # 缓存控制：只缓存pages，和原逻辑一致
            if len(chapter_cache) >= MAX_CACHE_CHAPTERS:
                oldest = list(chapter_cache.keys())[0]
                del chapter_cache[oldest]
                gc.collect()

            chapter_cache[chapter_index] = pages  # 关键：恢复只存pages
        else:
            print(f"fetch_chapter_pages: 章节 {chapter_index} 获取失败")
    except Exception as e:
        print(f"fetch_chapter_pages 异常: {e}")
    finally:
        is_fetching = False

    return pages

# -------------- 绘图工具 --------------
def draw_text_ellipsis(c, x, y, text, max_width):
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
    global canvas, book_list, page_index, page_indicator, book_areas, label0
    print(book_list)
    
    # 确保 canvas 存在
    if not canvas: return

    canvas.fillScreen(0xeeeeee)
    book_areas = []
    canvas.setTextSize(1)
    canvas.setTextColor(0x000000, 0xeeeeee)

    start = page_index * page_size
    end = min(len(book_list), start + page_size)

    # 如果没有书
    if len(book_list) == 0:
        canvas.setCursor(50, 400)
        canvas.print("SD卡中未找到书籍")
        canvas.setCursor(50, 450)
        canvas.print("请将 .txt 和 .idx 放入 /sd/res/book")

    for i, idx in enumerate(range(start, end)):
        print(i)
        print(idx)
        y = 40 + i * 210
        book = book_list[idx]
        area = (20, y, 520, y + 190, idx)
        book_areas.append(area)
        
        canvas.setTextSize(1)
        draw_text_ellipsis(canvas, 20, y, book["name"], 480)
        
        canvas.setTextSize(0.8)
        draw_text_ellipsis(canvas, 20, y + 50, "作者：" + book['author'], 480)
        draw_text_ellipsis(canvas, 20, y + 100, "已读章节：" + str(book['durChapterTitle']), 480)
        
        # 本地模式下 latestChapterTitle 可能没意义，或者可以显示总大小
        #draw_text_ellipsis(canvas, 20, y + 150, "进度更新：" + time.localtime(book['durChapterTime']/1000)[0:3].__str__(), 480)
        
        canvas.setTextSize(1.2)
        line_y = y + 190
        for x in range(20, 520, 20):
            canvas.drawLine(x, line_y, x+10, line_y, 0x7BEF)

    # 底部按钮
    canvas.setTextSize(1)
    canvas.setTextColor(0x000000, 0xeeeeee)
    
    canvas.drawRect(0, 880, 100, 60, 0x000000)
    canvas.setCursor(18, 890); canvas.print("刷新")
    
    canvas.drawRect(100, 880, 170, 60, 0x000000)
    canvas.setCursor(137, 890); canvas.print("上一页")
    
    canvas.drawRect(270, 880, 440, 60, 0x000000)
    canvas.setCursor(307, 890); canvas.print("下一页")
    
    canvas.drawRect(440, 880, 540, 60, 0x000000)
    canvas.setCursor(458, 890); canvas.print("关机")

    page_indicator = 'bookshelf'
    canvas.push(0, 0)
    if label0: label0.setVisible(True)
    gc.collect()

# -------------- 清空阅读返回书架 --------------
def back_to_bookshelf():
    global canvas_0, canvas_1, reader_book, reader_pages, reader_page_index, reader_chapter_index, chapter_cache, current_canvas_id
    global prev_canvas_id, next_canvas_id
    
    reader_book = None
    reader_pages = []
    reader_page_index = 0
    reader_chapter_index = None
    chapter_cache = {}
    
    current_canvas_id = 0
    next_canvas_id = 1
    prev_canvas_id = 2
    
    gc.collect()
    page_indicator = 'bookshelf'
    draw_list()

# -------------- 阅读绘制 (保留原逻辑) --------------
def draw_reader_page(page_idx, c=None, display=True, lines_data=None):
    global canvas_0, canvas_1, reader_pages, reader_page_index
    if c is None:
        c = canvas_0
    
    c.fillScreen(0xeeeeee)
    c.setTextSize(1)
    c.setTextColor(0x000000, 0xeeeeee)

    if lines_data is not None:
        lines = lines_data
    else:
        lines = reader_pages[page_idx] if 0 <= page_idx < len(reader_pages) else []
    
    y_start = 30
    line_h = max(16, FONT_LINE_HEIGHT + LINE_GAP)

    for i, line in enumerate(lines):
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
    gc.collect()

# ---------- 三级缓冲逻辑 (保留原逻辑) ----------
def _get_remaining_canvas_id(a,b):
    for i in range(3):
        if i!=a and i!=b:
            return i
    return 0

def _push_and_rotate_for_next():
    global prev_canvas_id, current_canvas_id, next_canvas_id, canvases
    canvases[next_canvas_id].push(0,0)
    new_prev = current_canvas_id
    new_curr = next_canvas_id
    new_next = _get_remaining_canvas_id(new_prev, new_curr)
    prev_canvas_id, current_canvas_id, next_canvas_id = new_prev, new_curr, new_next

def _push_and_rotate_for_prev():
    global prev_canvas_id, current_canvas_id, next_canvas_id, canvases
    canvases[prev_canvas_id].push(0,0)
    new_next = current_canvas_id
    new_curr = prev_canvas_id
    new_prev = _get_remaining_canvas_id(new_curr, new_next)
    prev_canvas_id, current_canvas_id, next_canvas_id = new_prev, new_curr, new_next

# -------------- 进入阅读 --------------
def enter_reader_with_book(book):
    global reader_pages, reader_page_index, canvas_0, canvas_1, reader_book, page_indicator
    global reader_chapter_index, chapter_cache, current_canvas_id, prev_canvas_id, next_canvas_id
    
    reader_book = book
    # 确保是 int
    try:
        reader_chapter_index = int(book.get('durChapterIndex', 1))
    except:
        reader_chapter_index = 1
        
    chapter_cache = {}
    
    print(f"打开书籍: {book.get('name')}, 章节: {reader_chapter_index}")
    
    pages = fetch_chapter_pages(book, reader_chapter_index)
    if pages is None:
        print("无法获取初始章节，请检查 .idx 文件")
        return False
        
    reader_pages = pages
    reader_page_index = 0
    page_indicator = 'reader'
    
    # 重置画布索引
    current_canvas_id = 0
    next_canvas_id = 1
    prev_canvas_id = 2
    
    # 绘制当前页
    canvases[current_canvas_id] = canvases[current_canvas_id]
    draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
    
    # 预绘下一页
    if reader_page_index + 1 < len(reader_pages):
        draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
    else:
        # 预绘上一章最后页 (应对开头回翻)
        prev_idx = reader_chapter_index - 1
        if prev_idx >= 1: # 假设第1章是开始
            fetch_chapter_pages(book, prev_idx) # 确保入缓存
            if prev_idx in chapter_cache:
                lastpage = len(chapter_cache[prev_idx]) - 1
                if lastpage >= 0:
                    draw_reader_page(lastpage, c=canvases[prev_canvas_id], display=False, lines_data=chapter_cache[prev_idx][lastpage])

    _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
    return True

# -------------- 预取逻辑 --------------
def _prefetch_next_if_needed(book, chapter_index, pages, page_idx):
    # 接近当前章末尾时，预取下一章
    if page_idx >= max(0, len(pages) - 2):
        nxt = chapter_index + 1
        if nxt not in chapter_cache: 
            # 保存进度: 当预取下一章时，通常意味着用户即将或已经读完当前章
            # 但为了准确，通常在翻页动作发生时保存。这里仅做预取。
            fetch_chapter_pages(book, nxt)

# -------------- 触摸检测 --------------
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
    if label0:
        try:
            t = str((Power.getBatteryLevel()))+"%"
            label0.setText(t)
        except: pass
    last_title_update = time.ticks_ms()

# -------------- 初始化 --------------
def setup():
    global canvas, book_list, page_index, canvas_0, canvas_1, canvas_2, label0, last_title_update
    global canvases, prev_canvas_id, current_canvas_id, next_canvas_id
    
    M5.begin()
    Widgets.fillScreen(0xeeeeee)
    Display.setEpdMode(2)
    
    # 挂载 SD 卡
    try:
        sdcard.SDCard(slot=2, width=1, sck=14, miso=13, mosi=12, cs=4, freq=20000000)
        print("SD Card mounted.")
    except Exception as e:
        print("SD mount warning:", e)
        
    # 检查并创建目录
    check_dirs()
    
    title_0 = str((Power.getBatteryLevel()))+"%"
    label0 = Widgets.Label(title_0, 0, 5, 1.0, 0x000000, 0xeeeeee, Widgets.FONTS.DejaVu24)
    last_title_update = time.ticks_ms()

    # 初始化画布
    canvas = M5.Lcd.newCanvas(540, 980, 8, True)
    
    # 检查字体是否存在，否则回退默认
    font_to_use = FONT_PATH
    try:
        os.stat(font_to_use)
    except:
        print(f"Font not found at {font_to_use}, using system font.")
        # 这里可能需要设置为 None 或者一个存在的系统字体路径
        # font_to_use = Widgets.FONTS.DejaVu18 
        # 注意: setFont 需要路径字符串，如果是内置枚举可能不兼容，这里假设用户一定放了字体
    
    canvas.setFont(font_to_use)
    
    # 初始化分页参数
    init_pagination_metrics(canvas)
    
    # 阅读画布
    canvas_0 = M5.Lcd.newCanvas(540, 980, 8, True)
    canvas_0.setFont(font_to_use)
    
    canvas_1 = M5.Lcd.newCanvas(540, 980, 8, True)
    canvas_1.setFont(font_to_use)
    
    canvas_2 = M5.Lcd.newCanvas(540, 980, 8, True)
    canvas_2.setFont(font_to_use)
    
    canvases[0] = canvas_0
    canvases[1] = canvas_1
    canvases[2] = canvas_2
    
    prev_canvas_id = 2
    current_canvas_id = 0
    next_canvas_id = 1

    # 获取书架 (本地扫描)
    book_list = getBookshelf()
    page_index = 0
    draw_list()
    time.sleep_ms(500)

# -------------- 主循环 (逻辑稍微调整适配本地保存) --------------
def loop():
    global page_index, book_list, page_indicator, last_touch_pos, is_touched, last_touch_time, last_title_update
    global reader_page_index, reader_pages, reader_book, reader_chapter_index, chapter_cache
    global last_interaction_ts, is_fetching
    global canvases, current_canvas_id, next_canvas_id, prev_canvas_id

    M5.update()

    # 书架按键
    if page_indicator == 'bookshelf':
        current_time = time.ticks_ms()
        if time.ticks_diff(current_time, last_title_update) >= 60000:
            title_update()
        if BtnB.wasClicked():
            book_list = getBookshelf()
            page_index = 0
            draw_list()
        if BtnA.wasClicked():
            if page_index > 0:
                page_index -= 1
                draw_list()
        if BtnC.wasClicked():
            max_page = (len(book_list) - 1) // page_size
            if page_index < max_page:
                page_index += 1
                draw_list()

    # 阅读按键
    elif page_indicator == 'reader':
        if BtnA.wasClicked(): # 上一页
            last_interaction_ts = time.ticks_ms()
            if reader_page_index > 0:
                reader_page_index -= 1
                _push_and_rotate_for_prev()
                if reader_page_index + 1 < len(reader_pages):
                    draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
                _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
            else:
                # 翻回上一章
                prev_idx = reader_chapter_index - 1
                # 假设第一章是 1
                if prev_idx >= 1:
                    pages_prev = chapter_cache.get(prev_idx) or fetch_chapter_pages(reader_book, prev_idx)
                    if pages_prev:
                        reader_chapter_index = prev_idx
                        reader_pages = pages_prev
                        reader_page_index = max(0, len(reader_pages) - 1)
                        saveBookProgress(reader_book, reader_chapter_index) # 保存进度
                        
                        draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
                        if reader_page_index - 1 >= 0:
                            draw_reader_page(reader_page_index - 1, c=canvases[prev_canvas_id], display=False)
                        _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)

        if BtnC.wasClicked(): # 下一页
            last_interaction_ts = time.ticks_ms()
            if reader_page_index < len(reader_pages) - 1:
                reader_page_index += 1
                _push_and_rotate_for_next()
                if reader_page_index + 1 < len(reader_pages):
                    draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
                else:
                    # 预绘下一章
                    next_idx = reader_chapter_index + 1
                    if next_idx in chapter_cache or fetch_chapter_pages(reader_book, next_idx):
                        if next_idx in chapter_cache and chapter_cache[next_idx]:
                             draw_reader_page(0, c=canvases[next_canvas_id], display=False, lines_data=chapter_cache[next_idx][0])
                _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)

            else:
                # 翻到下一章
                next_idx = reader_chapter_index + 1
                pages_next = chapter_cache.get(next_idx) or fetch_chapter_pages(reader_book, next_idx)
                
                if pages_next:
                    reader_chapter_index = next_idx
                    reader_pages = pages_next
                    reader_page_index = 0
                    saveBookProgress(reader_book, reader_chapter_index) # 保存进度

                    Display.setEpdMode(1)
                    _push_and_rotate_for_next()
                    if len(reader_pages) > 1:
                        draw_reader_page(1, c=canvases[next_canvas_id], display=False)
                    Display.setEpdMode(2)
                    _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
        
        if BtnB.wasClicked():
            # 保存并退出
            saveBookProgress(reader_book, reader_chapter_index)
            title_update()
            book_list = getBookshelf()
            back_to_bookshelf()

    # 触摸处理
    touch_count = M5.Touch.getCount()
    current_time = time.ticks_ms()

    if touch_count > 0:
        x, y = M5.Touch.getX(), M5.Touch.getY()
        if (not is_touched) and time.ticks_diff(current_time, last_touch_time) > debounce_ms:
            if (x, y) != last_touch_pos:
                last_interaction_ts = current_time

                if page_indicator == 'bookshelf':
                    if check_touch_in_area(0, 880, 100, 940): # 刷新
                        book_list = getBookshelf()
                        page_index = 0
                        draw_list()
                    elif check_touch_in_area(100, 880, 270, 940): # Prev
                        if page_index > 0:
                            page_index -= 1
                            draw_list()
                    elif check_touch_in_area(270, 880, 440, 940): # Next
                        max_page = (len(book_list) - 1) // page_size
                        if page_index < max_page:
                            page_index += 1
                            draw_list()
                    elif check_touch_in_area(440, 880, 540, 940): # Off
                        M5.Lcd.clear(0x000000)
                        time.sleep(1)
                        Power.powerOff()
                    else:
                        # 点击书籍
                        for (x1, y1, x2, y2, idx) in book_areas:
                            if x1 <= x <= x2 and y1 <= y <= y2:
                                ok = enter_reader_with_book(book_list[idx])
                                break

                elif page_indicator == 'reader':
                    px, py = x, y
                    # 底部返回
                    if check_touch_in_area(0, 860, 100, 960):
                      Display.setEpdMode(1)
                      canvases[current_canvas_id].push(0, 0)
                      Display.setEpdMode(2)
                    elif check_touch_in_area(0, 0, 100, 100): # 也可以设定左上角返回
                      saveBookProgress(reader_book, reader_chapter_index)
                      title_update()
                      book_list = getBookshelf()
                      back_to_bookshelf()
                    else:
                        # 翻页区域
                        if check_touch_point_in_rect(px, py, touch_zones['prev']):
                            # 模拟按A键逻辑 (代码略去重复，直接复制按键逻辑即可，或封装成函数)
                            # 简单起见，这里触发 BtnA 的逻辑（实际工程应封装 flip_prev()）
                             if reader_page_index > 0:
                                reader_page_index -= 1
                                _push_and_rotate_for_prev()
                                if reader_page_index + 1 < len(reader_pages):
                                    draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
                             else:
                                prev_idx = reader_chapter_index - 1
                                if prev_idx >= 1:
                                    pages_prev = chapter_cache.get(prev_idx) or fetch_chapter_pages(reader_book, prev_idx)
                                    if pages_prev:
                                        reader_chapter_index = prev_idx
                                        reader_pages = pages_prev
                                        reader_page_index = max(0, len(reader_pages) - 1)
                                        saveBookProgress(reader_book, reader_chapter_index)
                                        draw_reader_page(reader_page_index, c=canvases[current_canvas_id], display=True)
                                        if reader_page_index - 1 >= 0:
                                            draw_reader_page(reader_page_index - 1, c=canvases[prev_canvas_id], display=False)
                            
                        elif check_touch_point_in_rect(px, py, touch_zones['next']):
                            # 模拟按C键逻辑
                            if reader_page_index < len(reader_pages) - 1:
                                reader_page_index += 1
                                _push_and_rotate_for_next()
                                if reader_page_index + 1 < len(reader_pages):
                                    draw_reader_page(reader_page_index + 1, c=canvases[next_canvas_id], display=False)
                                else:
                                    next_idx = reader_chapter_index + 1
                                    if next_idx in chapter_cache or fetch_chapter_pages(reader_book, next_idx):
                                        if next_idx in chapter_cache and chapter_cache[next_idx]:
                                             draw_reader_page(0, c=canvases[next_canvas_id], display=False, lines_data=chapter_cache[next_idx][0])
                                _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)
                            else:
                                next_idx = reader_chapter_index + 1
                                pages_next = chapter_cache.get(next_idx) or fetch_chapter_pages(reader_book, next_idx)
                                if pages_next:
                                    reader_chapter_index = next_idx
                                    reader_pages = pages_next
                                    reader_page_index = 0
                                    saveBookProgress(reader_book, reader_chapter_index)
                                    Display.setEpdMode(1)
                                    _push_and_rotate_for_next()
                                    if len(reader_pages) > 1:
                                        draw_reader_page(1, c=canvases[next_canvas_id], display=False)
                                    Display.setEpdMode(2)
                                    _prefetch_next_if_needed(reader_book, reader_chapter_index, reader_pages, reader_page_index)

                last_touch_pos = (x, y)
            last_touch_time = current_time
        is_touched = True
    else:
        is_touched = False

    # 自动保存策略：为防止频繁写SD卡，可以在退出或翻章时保存，或者定时保存
    # 本代码中已在 翻章 和 退出 时调用 saveBookProgress

    # 休眠判断
    now = time.ticks_ms()
    can_sleep = (page_indicator == 'reader') and (not is_fetching) and (not is_touched) and (time.ticks_diff(now, last_interaction_ts) > IDLE_MS)
    if can_sleep:
        # 这里可以加入浅睡眠逻辑
        pass

if __name__ == '__main__':
    try:
        setup()
        while True:
            loop()
    except (Exception, KeyboardInterrupt) as e:
        print(e)