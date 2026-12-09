import socket
import threading
import configparser
import os
import re
import time
import select
import json
import sys
from collections import deque

# =====添加缓存库=====
try:
    from cachetools import TTLCache
    HAS_CACHETOOLS = True
except ImportError:
    HAS_CACHETOOLS = False

def get_base_path():
    if getattr(sys, 'frozen', False):
        # 打包成exe后：配置文件/数据保存在exe所在目录
        # （sys._MEIPASS是每次启动的临时解压目录，写入的文件退出后会丢失）
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))

CONFIG_FILE = os.path.join(get_base_path(), 'config.ini')
# 监控端专用配置文件（与采集端共用的 config.ini 分离，IP变化时只需修改此文件）
MONITOR_CONFIG_FILE = os.path.join(get_base_path(), 'monitor_config.ini')

# 添加颜色常量定义
CONNECTED_COLOR = '#4CAF50'  # 绿色
ALERT_COLOR = '#F44336'      # 红色
DISCONNECTED_COLOR = '#E0E0E0'  # 灰色
CONNECTED_HOVER_COLOR = '#45a049'  # 绿色悬停
ALERT_HOVER_COLOR = '#d32f2f'  # 红色悬停

# 存储座位号和对应按钮状态的字典
seat_status = {str(i): DISCONNECTED_COLOR for i in range(1, 41)}
# 存储座位号和对应连接状态的字典
seat_connected = {str(i): False for i in range(1, 41)}
# 存储座位号和对应连接的字典
seat_connections = {str(i): None for i in range(1, 41)}
# 存储座位号和对应IP地址的字典
seat_ips = {str(i): None for i in range(1, 41)}
# 存储座位号和学号的映射关系（座位号 -> 学号）
seat_to_student_id = {}
# 存储学号和座位号的映射关系（学号 -> 座位号）
student_id_to_seat = {}
# 存储座位设备状态备注（座位号 -> {"text": "设备断开"/"设备连接", "time": "..."}）
seat_device_remark = {}
# 线程锁
lock = threading.Lock()
# 日志队列
log_queue = []
# 日志更新标志
log_updated = threading.Event()
# 监控端状态
is_monitoring = False
# 添加心跳超时检查
heartbeat_timeouts = {str(i): 0 for i in range(1, 41)}  # 存储最后一次心跳时间
HEARTBEAT_TIMEOUT = 120  # 心跳超时时间(秒)
DATA_TIMEOUT = 60  # 数据超时时间(秒) - 超过1分钟没收到数据判定为断开
# 记录最后一次接收心跳的时间
last_heartbeat_time = {}
# TCP服务器相关功能实现
tcp_server_socket = None
tcp_server_thread = None
tcp_running = False
tcp_stop_event = threading.Event()
tcp_clients = {}
tcp_buffer = {}
tcp_lock = threading.Lock()
tcp_buffer_size = 4096
tcp_timeout = 120  # 假设一个合理的超时时间

# HTTP服务器相关功能实现
http_server_port = 8000  # HTTP服务器端口
http_server = None
http_server_thread = None
http_running = False

# =====添加 Flask =====
from flask import Flask, request, jsonify, render_template
from werkzeug.serving import make_server

if getattr(sys, 'frozen', False):
    base_dir = sys._MEIPASS
else:
    base_dir = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, template_folder=os.path.join(base_dir, 'templates'))
flask_server = None

# 网页端日志缓冲区（用于前端轮询显示日志）
WEB_LOG_MAX = 500
web_log_buffer = deque(maxlen=WEB_LOG_MAX)
web_log_lock = threading.Lock()

# 启动参数（监控IP和端口，通过网页端配置或启动时传入）
config_host = None
config_port = None
# 存储学生生理数据的缓存，每个座位存储最多60条数据，数据有效期30分钟
# 使用TTLCache可以自动清理过期数据，提高访问速度
if HAS_CACHETOOLS:
    student_physiological_data = TTLCache(maxsize=40, ttl=1800)  # 40个座位，数据有效期30分钟
else:
    student_physiological_data = {}  # 回退到普通字典
# 生理数据锁
physiological_data_lock = threading.Lock()
# 数据保留数量 - 保留最新的60条数据（每分钟60秒，每秒一条）
DATA_RETENTION_COUNT = 60

# ========== 网页端兼容用的 Dummy Tk 对象 ==========
# 以下定义是为了让残留的 root.after(0, lambda ...) 等调用不会报错
# root.after() 被设为无操作（lambda 体不会被执行，因此 Tk 控件引用不会触发 NameError）
class _DummyRoot:
    def after(self, *args, **kwargs): pass
    def destroy(self): pass
    def protocol(self, *args, **kwargs): pass
    def mainloop(self): pass

class _DummyTk:
    NORMAL = 'normal'
    DISABLED = 'disabled'
    END = 'end'
    def __getattr__(self, name):
        # 对 tk.Label / tk.Button / tk.Frame 等返回一个 dummy callable
        return lambda *a, **kw: _DummyWidget()

class _DummyWidget:
    def config(self, *a, **kw): pass
    def pack(self, *a, **kw): pass
    def grid(self, *a, **kw): pass
    def delete(self, *a, **kw): pass
    def insert(self, *a, **kw): pass
    def yview(self, *a, **kw): pass
    def after(self, *a, **kw): pass
    def set(self, *a, **kw): pass
    def get(self, *a, **kw): return ''
    def __getitem__(self, key): return self
    def tag_config(self, *a, **kw): pass

class _DummyMessagebox:
    def showerror(self, *a, **kw): pass
    def showinfo(self, *a, **kw): pass

root = _DummyRoot()
tk = _DummyTk()
messagebox = _DummyMessagebox()
seat_buttons = {}   # 空字典，update_button_color 会安全地 .get() 然后跳过
start_button = _DummyWidget()
status_label = _DummyWidget()
host_var = _DummyWidget()
port_var = _DummyWidget()
ip_entry = _DummyWidget()
port_entry = _DummyWidget()
save_button = _DummyWidget()
seats_grid = _DummyWidget()
seats_frame = _DummyWidget()
main_content_frame = _DummyWidget()
log_frame = _DummyWidget()
log_text = _DummyWidget()
log_scrollbar = _DummyWidget()
title_label = _DummyWidget()
copyright_label = _DummyWidget()
status_frame = _DummyWidget()
input_frame = _DummyWidget()
input_frame_inner = _DummyWidget()
# ==============================
# Flask API接口
# ==============================

@app.route('/api/status', methods=['GET','POST'])
def get_status():

    status = {
        "monitoring": is_monitoring,
        "tcp_running": tcp_running,
        "http_running": http_running
    }

    return jsonify(status)


@app.route('/api/physiological', methods=['GET','POST'])
@app.route('/api/physiological/<identifier>', methods=['GET','POST'])
def physiological_data(identifier=None):
    """处理生理数据的GET和POST请求，支持座位号和学号查询
    
    支持的查询方式：
    - GET /api/physiological/15 (路径参数-座位号)
    - GET /api/physiological/2023001 (路径参数-学号)
    - GET /api/physiological?seat_number=15 (查询参数-座位号)
    - GET /api/physiological?student_id=2023001 (查询参数-学号)
    """
    log_message(f"HTTP请求 - 标识符: {identifier}, 查询参数: {request.args}", "DEBUG")
    
    def get_seat_number(ident):
        """根据标识符获取座位号（支持座位号和学号）"""
        if not ident:
            return None
        ident_str = str(ident)
        # 首先尝试直接作为座位号
        if ident_str in seat_status:
            return ident_str
        # 尝试作为学号查找对应的座位号
        if ident_str in student_id_to_seat:
            return student_id_to_seat[ident_str]
        return ident_str
    
    # 优先从查询参数获取
    student_id_param = request.args.get('student_id')
    seat_number_param = request.args.get('seat_number')
    
    if student_id_param:
        seat_number = get_seat_number(student_id_param)
    elif seat_number_param:
        seat_number = get_seat_number(seat_number_param)
    elif identifier:
        seat_number = get_seat_number(identifier)
    else:
        return jsonify({"error": "Missing seat_number or student_id parameter"}), 400
    
    if request.method == 'GET':
        """获取指定座位或学号的生理数据（最新的60条数据）"""
        with physiological_data_lock:
            all_data = student_physiological_data.get(seat_number, [])
            data = all_data[:DATA_RETENTION_COUNT]
            log_message(f"HTTP GET - 座位号: {seat_number}, 数据条数: {len(data)}", "DEBUG")

        return jsonify({"data": data, "count": len(data), "seat_number": seat_number})
    
    elif request.method == 'POST':
        """存储生理数据到指定座位，保留最新的60条数据"""
        data = request.json
        
        log_message(f"HTTP POST - 座位号: {seat_number}", "DEBUG")
        
        with physiological_data_lock:
            if seat_number not in student_physiological_data:
                student_physiological_data[seat_number] = []
            
            student_physiological_data[seat_number].insert(0, data)
            
            student_physiological_data[seat_number] = student_physiological_data[seat_number][:DATA_RETENTION_COUNT]
            
            # 对于TTLCache，需要重新设置值以更新TTL
            if HAS_CACHETOOLS:
                student_physiological_data[seat_number] = student_physiological_data[seat_number]
            
            log_message(f"HTTP POST - 座位号 {seat_number} 已存储，当前共 {len(student_physiological_data[seat_number])} 条", "DEBUG")

        return jsonify({"success": True, "count": len(student_physiological_data[seat_number]), "seat_number": seat_number})


@app.route('/api/physiological/all', methods=['GET', 'POST'])
def get_all_physiological_data():
    """获取所有座位的生理数据

    查询参数：
    - include_data: 是否包含完整数据数组，默认true。设为false只返回元数据（座位号、数据条数等）
    - only_with_data: 是否只返回有数据的座位，默认false返回所有座位

    返回所有座位的生理数据及相关信息（连接状态、IP、学号、数据条数等）
    """
    include_data = request.args.get('include_data', 'true').lower() != 'false'
    only_with_data = request.args.get('only_with_data', 'false').lower() == 'true'

    all_seats_data = {}
    connected_count = 0
    seats_with_data = 0

    with physiological_data_lock:
        for seat_number in seat_status.keys():
            data_list = student_physiological_data.get(seat_number, [])
            data = data_list[:DATA_RETENTION_COUNT]

            # 如果只需要有数据的座位，跳过无数据的座位
            if only_with_data and len(data) == 0:
                continue

            # 将颜色状态转换为可读的状态文本
            status_color = seat_status.get(seat_number)
            if status_color == CONNECTED_COLOR:
                status_text = "connected"
            elif status_color == ALERT_COLOR:
                status_text = "alert"
            else:
                status_text = "disconnected"

            seat_info = {
                "seat_number": seat_number,
                "count": len(data),
                "connected": seat_connected.get(seat_number, False),
                "student_id": seat_to_student_id.get(seat_number),
                "ip": seat_ips.get(seat_number),
                "status": status_text,
                "device_remark": seat_device_remark.get(seat_number)
            }

            if include_data:
                seat_info["data"] = data

            all_seats_data[seat_number] = seat_info

            if seat_connected.get(seat_number, False):
                connected_count += 1
            if len(data) > 0:
                seats_with_data += 1

    response = {
        "total_seats": len(all_seats_data),
        "connected_seats": connected_count,
        "seats_with_data": seats_with_data,
        "seats": all_seats_data
    }

    log_message(
        f"HTTP GET - 获取所有座位数据，共{len(all_seats_data)}个座位，"
        f"{connected_count}个已连接，{seats_with_data}个有数据",
        "DEBUG"
    )

    return jsonify(response)


@app.route('/api/seats', methods=['GET'])
def get_all_seats_status():
    """获取所有座位的状态概览（不含生理数据明细）

    轻量级接口，返回每个座位的连接状态、IP地址、学号、数据条数等信息，
    适用于需要快速了解整体座位状态的场景。
    """
    seats_status = {}
    connected_count = 0

    with physiological_data_lock:
        for seat_number in seat_status.keys():
            data_count = len(student_physiological_data.get(seat_number, []))

            is_connected = seat_connected.get(seat_number, False)
            if is_connected:
                connected_count += 1

            # 将颜色状态转换为可读的状态文本
            status_color = seat_status.get(seat_number)
            if status_color == CONNECTED_COLOR:
                status_text = "connected"
            elif status_color == ALERT_COLOR:
                status_text = "alert"
            else:
                status_text = "disconnected"

            seats_status[seat_number] = {
                "seat_number": seat_number,
                "connected": is_connected,
                "status": status_text,
                "ip": seat_ips.get(seat_number),
                "student_id": seat_to_student_id.get(seat_number),
                "data_count": data_count,
                "device_remark": seat_device_remark.get(seat_number)
            }

    response = {
        "total_seats": len(seats_status),
        "connected_seats": connected_count,
        "seats": seats_status
    }

    log_message(
        f"HTTP GET - 获取所有座位状态，共{len(seats_status)}个座位，{connected_count}个已连接",
        "DEBUG"
    )

    return jsonify(response)


@app.route('/api/student/question', methods=['GET', 'POST'])
def handle_student_question():
    """处理学生提问，返回对应的手环数据"""
    try:
        # 尝试从请求中获取数据，支持多种Content-Type和请求方法
        data = {}
        
        # 首先尝试从查询参数中获取（支持GET请求）
        if request.args:
            data = request.args.to_dict()
        # 然后尝试从JSON数据中获取（支持POST请求）
        elif request.json:
            data = request.json
        # 尝试从form数据中获取（支持POST请求）
        elif request.form:
            data = request.form.to_dict()
        # 最后尝试从原始数据中解析（支持POST请求）
        else:
            try:
                import json
                raw_data = request.get_data(as_text=True)
                if raw_data:
                    data = json.loads(raw_data)
            except Exception as json_error:
                log_message(f"解析请求数据时出错: {json_error}", "WARNING")

        log_message(f"收到学生提问请求: {data}")

        # 提取座位号或学号
        seat_number = data.get('seat_number') or data.get('student_id')
        
        if not seat_number:
            return jsonify({"error": "Missing seat_number or student_id"}), 400

        # 确保座位号是字符串
        seat_number_str = str(seat_number)

        # 检查座位是否存在且已连接
        if seat_number_str not in seat_connected or not seat_connected[seat_number_str]:
            return jsonify({"error": f"Seat {seat_number} is not connected"}), 404

        # 获取学生的生理数据（最新的6条数据）
        with physiological_data_lock:
            all_data = student_physiological_data.get(seat_number_str, [])
            physiological_data = all_data[:DATA_RETENTION_COUNT]

        # 构建响应
        response = {
            "seat_number": seat_number_str,
            "connected": True,
            "physiological_data": physiological_data,
            "count": len(physiological_data),
            "message": "Successfully retrieved student data"
        }

        # 安全地记录日志，避免数据格式问题
        try:
            log_message(f"返回学生 {seat_number} 的手环数据，共 {len(physiological_data)} 条")
        except Exception as log_error:
            log_message(f"记录日志时出错: {log_error}", "WARNING")
            
        return jsonify(response)

    except Exception as e:
        log_message(f"处理学生提问时出错: {e}", "ERROR")
        return jsonify({"error": str(e)}), 500


# ======================
# 网页首页 & 控制接口
# ======================

@app.route('/', methods=['GET'])
def web_index():
    """渲染网页版监控界面"""
    return render_template('index.html')


@app.route('/api/logs', methods=['GET'])
def get_logs_api():
    """获取系统日志（供前端轮询）"""
    logs = get_web_logs()
    return jsonify({"logs": logs, "count": len(logs)})


@app.route('/api/server/start', methods=['POST'])
def api_server_start():
    """通过网页端启动监控服务器"""
    global config_host, config_port
    try:
        # 优先使用已保存的配置，其次从请求参数获取
        host, port = read_config()
        # 也允许请求参数覆盖（例如第一次启动还没配置文件时）
        req_host = request.args.get('host') or (request.json or {}).get('host') if request.json else None
        req_port = request.args.get('port') or (request.json or {}).get('port') if request.json else None

        if not host or not port:
            if req_host and req_port:
                host, port = req_host, int(req_port)
            else:
                return jsonify({"success": False, "error": "未找到有效配置，请先在 monitor_config.ini 中设置 monitor_ip 和 monitor_port"}), 400

        config_host, config_port = host, int(port)

        # 如果已在运行，直接返回成功
        if is_monitoring and tcp_running:
            return jsonify({"success": True, "message": "服务器已在运行"})

        # 在新线程中启动，避免阻塞 HTTP 请求
        threading.Thread(target=start_monitor_web, daemon=True).start()
        return jsonify({"success": True, "message": "正在启动监控服务器...", "host": host, "port": port})
    except Exception as e:
        log_message(f"API 启动服务器失败: {e}", "ERROR")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/server/stop', methods=['POST'])
def api_server_stop():
    """通过网页端停止监控服务器"""
    try:
        if not is_monitoring and not tcp_running:
            return jsonify({"success": True, "message": "服务器未在运行"})

        threading.Thread(target=end_monitor_web, daemon=True).start()
        return jsonify({"success": True, "message": "正在停止监控服务器..."})
    except Exception as e:
        log_message(f"API 停止服务器失败: {e}", "ERROR")
        return jsonify({"success": False, "error": str(e)}), 500


@app.route('/api/config', methods=['GET', 'POST'])
def api_config():
    """获取或保存配置（host/port）"""
    global config_host, config_port
    if request.method == 'GET':
        host, port = read_config()
        return jsonify({
            "host": host or "",
            "port": port or "",
            "current_host": config_host or "",
            "current_port": config_port or ""
        })
    else:  # POST
        data = request.json or request.args
        host = data.get('host', '')
        port = data.get('port', '')
        if not validate_ip(host) or not validate_port(port):
            return jsonify({"success": False, "error": "IP地址或端口号格式不正确"}), 400
        # 保存到监控端专用配置文件（不覆盖采集端共用的 config.ini）
        config = configparser.ConfigParser()
        config['Settings'] = {
            'monitor_ip': host, 'monitor_port': str(port)
        }
        with open(MONITOR_CONFIG_FILE, 'w', encoding='utf-8') as f:
            config.write(f)
        config_host, config_port = host, int(port)
        log_message(f"配置已保存: {host}:{port}")
        return jsonify({"success": True, "host": host, "port": port})


# 用于网页端的启动/停止包装函数（不依赖 Tkinter 控件）
def start_monitor_web():
    """网页端启动监控的无 Tkinter 版本（只负责启动 TCP，HTTP 已由 main 预先启动）"""
    global is_monitoring
    host, port = config_host, config_port
    if not host or not port:
        log_message("启动失败：缺少 host/port 配置", "ERROR")
        return

    log_message(f"网页端触发启动监控，目标: {host}:{port}")

    # 确保 HTTP 服务器也在运行（网页端点启动时可能还没配置过）
    if not http_running:
        http_success = start_http_server()
        if not http_success:
            log_message("HTTP 服务器启动失败，无法提供网页端服务", "ERROR")

    tcp_success = start_tcp_server(host, port)
    log_message(f"TCP 服务器启动结果: {tcp_success}")

    if tcp_success:
        is_monitoring = True
        log_message(f"监控端已启动，TCP: {host}:{port}, HTTP: {http_server_port}", "SUCCESS")
        # 启动心跳检测线程
        threading.Thread(target=heartbeat_checker, daemon=True).start()
    else:
        is_monitoring = False
        log_message("TCP 服务器启动失败，请检查 IP/端口 配置是否正确", "ERROR")
        stop_tcp_server()


def end_monitor_web():
    """网页端停止监控的无 Tkinter 版本"""
    global is_monitoring
    log_message("网页端触发停止监控...")
    try:
        stop_tcp_server()
        stop_http_server()
        tcp_running = False
        tcp_stop_event.set()
        # 清理连接和状态
        with lock:
            for seat in list(seat_connections.keys()):
                if seat_connections[seat]:
                    seat_connections[seat] = None
                    seat_ips[seat] = None
                    seat_connected[seat] = False
                    seat_status[seat] = ALERT_COLOR
        with physiological_data_lock:
            student_physiological_data.clear()
        is_monitoring = False
        log_message("监控端已关闭", "SUCCESS")
    except Exception as e:
        log_message(f"停止监控端时出错: {e}", "ERROR")
        is_monitoring = False


# ======================
# Flask服务器线程
# ======================

class FlaskServerThread(threading.Thread):

    def __init__(self):
        threading.Thread.__init__(self)
        self.server = make_server("0.0.0.0", http_server_port, app)
        self.ctx = app.app_context()
        self.ctx.push()

    def run(self):
        log_message(f"Flask服务器启动，端口: {http_server_port}")
        self.server.serve_forever()

    def shutdown(self):
        self.server.shutdown()
# 存储座位号和最后活动时间的字典
seat_last_activity = {str(i): 0 for i in range(1, 41)}

# 修改日志记录函数，增加更详细的时间戳和级别
def log_message(message, level="INFO"):
    # 获取详细的时间戳
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    formatted_message = f"[{timestamp}] [{level}] {message}"

    # 先打印到控制台，确保日志不丢失
    print(formatted_message, flush=True)

    # 添加到网页端日志缓冲区（前端可通过 /api/logs 轮询获取）
    with web_log_lock:
        web_log_buffer.append(formatted_message)

# 添加函数便于调用特定级别的日志
def log_error(message):
    log_message(message, "ERROR")

def log_warning(message):
    log_message(message, "WARNING")

def log_success(message):
    log_message(message, "SUCCESS")

# 获取网页端日志（供前端轮询）
def get_web_logs():
    with web_log_lock:
        return list(web_log_buffer)

def read_config():
    """读取监控端配置：优先读取监控端专用配置文件 monitor_config.ini，
    若不存在则回退读取共用的 config.ini（保持向后兼容，不影响采集端）"""
    for config_file in (MONITOR_CONFIG_FILE, CONFIG_FILE):
        if not os.path.exists(config_file):
            continue
        config = configparser.ConfigParser()
        # 尝试多种编码方式读取配置文件
        encodings = ['utf-8', 'gbk', 'gb2312', 'latin1']
        for encoding in encodings:
            try:
                config.read(config_file, encoding=encoding)
                settings = config['Settings']
                # 尝试读取monitor_ip和monitor_port（兼容host/port旧配置项名称）
                host = settings.get('monitor_ip') or settings.get('host')
                port_str = settings.get('monitor_port') or settings.get('port')
                if host and port_str:
                    return host, int(port_str)
                break  # 文件存在但缺少配置项，尝试下一个文件
            except UnicodeDecodeError:
                continue
            except Exception as e:
                print(f"读取配置文件 {config_file} 时出错: {e}")
                break
    return None, None


def read_http_port():
    """从监控端专用配置文件读取网页端口（http_port），未配置时保持默认值 8000"""
    global http_server_port
    if not os.path.exists(MONITOR_CONFIG_FILE):
        return
    try:
        config = configparser.ConfigParser()
        config.read(MONITOR_CONFIG_FILE, encoding='utf-8')
        port_str = config['Settings'].get('http_port')
        if port_str and validate_port(port_str):
            http_server_port = int(port_str)
    except Exception as e:
        print(f"读取网页端口配置时出错: {e}")


def save_config():
    global host, port
    new_host = host_var.get()
    new_port = port_var.get()

    if not new_host or not new_port:
        log_message("请填写IP地址和端口号")
        return
    if not validate_ip(new_host):
        log_message("IP地址格式不正确，请重新填写")
        return
    if not validate_port(new_port):
        log_message("端口号格式不正确，请重新填写")
        return

    # 更新全局变量
    host = new_host
    port = int(new_port)

    # 写入配置文件
    config = configparser.ConfigParser()
    config['Settings'] = {
        'host': host,
        'port': str(port)
    }
    with open(CONFIG_FILE, 'w', encoding='utf-8') as configfile:
        config.write(configfile)
    log_message(f"配置保存成功，IP地址: {host}，端口号: {port}")
    host_var.set(host)
    port_var.set(str(port))


def validate_ip(ip):
    pattern = re.compile(r'^((25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)\.){3}(25[0-5]|2[0-4][0-9]|[01]?[0-9][0-9]?)$')
    return bool(pattern.match(ip))


def validate_port(port):
    try:
        port = int(port)
        return 0 <= port <= 65535
    except ValueError:
        return False


def start_or_stop_monitor():
    global is_monitoring
    try:
        log_message("点击了开始/停止按钮")
        if is_monitoring:
            log_message("当前状态为监控中，准备停止监控...")
            end_monitor()
        else:
            log_message("当前状态为未监控，准备启动监控...")
            start_monitor()
    except Exception as e:
        log_message(f"开始/停止监控时出错: {e}", "ERROR")
        # 打印更详细的错误堆栈
        import traceback
        error_details = traceback.format_exc()
        log_message(f"错误详情: {error_details}", "ERROR")
        # 显示错误消息框
        messagebox.showerror("错误", f"开始/停止监控时出错: {e}")
        # 重置状态
        is_monitoring = False
        start_button.config(text="启动监控端")


def start_monitor():
    global is_monitoring
    log_message("开始启动监控端...")
    host, port = host_var.get(), port_var.get()
    log_message(f"获取到配置: 主机={host}, 端口={port}")

    if not host or not port:
        log_message("请先正确配置IP地址和端口号", "ERROR")
        return

    if not validate_ip(host) or not validate_port(port):
        log_message("IP地址或端口号格式不正确，请重新填写", "ERROR")
        return

    try:
        port = int(port)
        log_message(f"准备启动TCP服务器，地址：{host}:{port}...")

        # 更新UI状态为"正在启动"，防止用户误操作
        start_button.config(text="正在启动...", state=tk.DISABLED)

        # 在单独的线程中启动TCP服务器和HTTP服务器
        def start_tcp_server_thread():
            global is_monitoring

            try:
                # 启动TCP服务器
                tcp_success = start_tcp_server(host, port)
                log_message(f"TCP服务器启动结果: {tcp_success}")

                # 启动HTTP服务器
                http_success = start_http_server()
                log_message(f"HTTP服务器启动结果: {http_success}")

                if tcp_success and http_success:
                    # 更新状态变量
                    is_monitoring = True

                    # 在主线程中更新UI
                    root.after(0, lambda: status_label.config(text=f"监控端已启动，TCP服务器: {host}:{port}, HTTP服务器: {http_server_port}"))
                    root.after(0, lambda: start_button.config(text="监控中，点击以结束", state=tk.NORMAL))

                    log_message(f"TCP服务器已启动，监听在{host}:{port}", "SUCCESS")
                    log_message(f"HTTP服务器已启动，监听端口: {http_server_port}", "SUCCESS")

                    # 启动心跳检测线程
                    log_message("准备启动心跳检测线程...")
                    thread = threading.Thread(target=heartbeat_checker, daemon=True)
                    thread.start()
                    log_message("已启动心跳检测线程")
                else:
                    # 启动失败，恢复UI状态
                    is_monitoring = False
                    root.after(0, lambda: start_button.config(text="启动监控端", state=tk.NORMAL))
                    if not tcp_success:
                        root.after(0, lambda: messagebox.showerror("错误", "TCP服务器启动失败"))
                        log_message("TCP服务器启动失败", "ERROR")
                    if not http_success:
                        root.after(0, lambda: messagebox.showerror("错误", "HTTP服务器启动失败"))
                        log_message("HTTP服务器启动失败", "ERROR")
                    # 停止已启动的服务器
                    stop_tcp_server()
                    stop_http_server()
            except Exception as e_server:
                # 发生错误时的处理
                log_message(f"启动监控端线程中出错: {e_server}", "ERROR")
                log_message(f"错误类型: {type(e_server).__name__}", "ERROR")

                # 打印更详细的错误堆栈
                import traceback
                error_details = traceback.format_exc()
                log_message(f"错误详情: {error_details}", "ERROR")

                # 恢复UI状态和全局标志
                is_monitoring = False
                root.after(0, lambda: start_button.config(text="启动监控端", state=tk.NORMAL))
                root.after(0, lambda err=str(e_server): messagebox.showerror("错误", f"启动监控端失败: {err}"))

                # 停止可能已启动的服务器
                try:
                    stop_tcp_server()
                    stop_http_server()
                except Exception as se:
                    log_message(f"尝试停止服务器时出错: {se}", "ERROR")

        # 启动服务器线程
        threading.Thread(target=start_tcp_server_thread, daemon=True).start()

    except Exception as e:
        log_message(f"准备启动监控端时出错: {e}", "ERROR")
        log_message(f"错误类型: {type(e).__name__}", "ERROR")

        # 打印更详细的错误堆栈
        import traceback
        error_details = traceback.format_exc()
        log_message(f"错误详情: {error_details}", "ERROR")

        # 恢复UI状态和全局标志
        is_monitoring = False
        start_button.config(text="启动监控端", state=tk.NORMAL)
        messagebox.showerror("错误", f"启动监控端失败: {e}")


def end_monitor():
    global is_monitoring

    try:
        # 更新UI状态
        log_message("正在停止监控端...")
        start_button.config(text="正在停止...", state=tk.DISABLED)

        # 使用线程关闭TCP服务器和HTTP服务器，避免阻塞UI线程
        def stop_tcp_server_thread():
            global is_monitoring, tcp_running

            try:
                # 停止TCP服务器
                stop_tcp_server()

                # 停止HTTP服务器
                stop_http_server()

                # 确保停止标志已设置
                tcp_running = False
                tcp_stop_event.set()

                # 清理连接
                for seat in list(seat_connections.keys()):
                    if seat_connections[seat]:
                        seat_connections[seat] = None
                        seat_ips[seat] = None
                        seat_connected[seat] = False
                        seat_status[seat] = ALERT_COLOR
                        # 在主线程中更新UI
                        root.after(0, lambda s=seat: update_button_color(s))

                # 清理生理数据
                with physiological_data_lock:
                    student_physiological_data.clear()

                # 更新状态
                is_monitoring = False

                # 在主线程中更新UI
                root.after(0, lambda: status_label.config(text="监控端已关闭"))
                root.after(0, lambda: start_button.config(text="启动监控端", state=tk.NORMAL))

                log_message("监控端已关闭", "SUCCESS")

            except Exception as e:
                log_message(f"停止监控端线程中出错: {e}", "ERROR")

                # 打印更详细的错误堆栈
                import traceback
                error_details = traceback.format_exc()
                log_message(f"错误详情: {error_details}", "ERROR")

                # 即使出错也标记为已停止
                is_monitoring = False
                tcp_running = False

                # 在主线程中更新UI
                root.after(0, lambda: start_button.config(text="启动监控端", state=tk.NORMAL))
                root.after(0, lambda err=str(e): messagebox.showerror("错误", f"停止监控端出错: {err}"))

        # 启动停止服务器线程
        threading.Thread(target=stop_tcp_server_thread, daemon=True).start()

    except Exception as e:
        log_message(f"关闭监控端失败: {e}", "ERROR")

        # 打印更详细的错误堆栈
        import traceback
        error_details = traceback.format_exc()
        log_message(f"错误详情: {error_details}", "ERROR")

        # 即使出错，也重置状态
        is_monitoring = False
        start_button.config(text="启动监控端", state=tk.NORMAL)
        messagebox.showerror("错误", f"停止监控端失败: {e}")


def close_connection(seat, conn):
    try:
        conn.close()
        seat_connections[seat] = None
        log_message(f"座位号{seat}的连接已关闭")
        time.sleep(0.1)  # 关闭连接后添加适当延迟，确保连接完全关闭
    except Exception as close_e:
        log_message(f"关闭座位号{seat}连接时出错: {close_e}")
        # 此处不进行删除操作，集中在end_monitor函数处理


def handle_received_message(message, conn=None, addr=None):
    global seat_status, seat_connected
    print(1111)
    if'seatNO.' in message:
        seat_number = re.search(r'seatNO.(\d+)', message).group(1)
        with lock:
            seat_connected[seat_number] = True
            seat_status[seat_number] = 'green'
            seat_connections[seat_number] = conn
            seat_ips[seat_number] = addr[0]
            update_button_color(seat_number)
            log_message(f"座位号{seat_number}连接成功，IP地址: {addr[0]}")
    elif message.get('type') == 'heartbeat':
        # 处理心跳消息，找到对应的座位号并发送心跳确认
        seat_number = message.get('seat_number')
        if seat_number:
            seat = str(seat_number)
            # 更新心跳时间
            last_heartbeat_time[seat] = time.time()
            # 发送心跳确认
            if conn:
                try:
                    send_tcp_message(conn, {
                        "type": "heartbeat_ack"
                    })
                    log_message(f"收到座位号{seat}的心跳，已发送确认")
                except Exception as e:
                    log_message(f"发送心跳确认失败: {e}")
        else:
            # 尝试通过IP查找座位号（兼容旧格式）
            for seat, ip in seat_ips.items():
                if ip == addr[0]:
                    # 更新心跳时间
                    last_heartbeat_time[seat] = time.time()
                    # 发送心跳确认
                    if conn:
                        try:
                            send_tcp_message(conn, {
                                "type": "heartbeat_ack"
                            })
                            log_message(f"收到座位号{seat}的心跳，已发送确认")
                        except Exception as e:
                            log_message(f"发送心跳确认失败: {e}")
                    break
    elif 'needhelp' in message:
        seat_number = re.search(r'seatNO.(\d+)', message).group(1)
        with lock:
            seat_status[seat_number] = ALERT_COLOR
            update_button_color(seat_number)
            log_message(f"座位号{seat_number}出现异常，IP地址: {addr[0]}")
            # 使用TCP发送消息
            if conn:
                try:
                    send_tcp_message(conn, {
                        "type": "ack"
                    })
                except Exception as e:
                    log_message(f"发送确认信号失败: {e}")
    elif 'disconnect' in message:
        for seat, ip in seat_ips.items():
            if ip == addr[0]:
                with lock:
                    seat_connected[seat] = False
                    seat_status[seat] = ALERT_COLOR
                    seat_connections[seat] = None
                    seat_ips[seat] = None
                    update_button_color(seat)
                    log_message(f"座位号{seat}断开连接，IP地址: {addr[0]}")
                    try:
                        # 使用TCP发送消息
                        send_tcp_message(conn, {
                            "type": "disconnect_ack"
                        })
                    except Exception as e:
                        log_message(f"发送断开连接确认消息失败: {e}")


def update_button_color(seat_number):
    button = seat_buttons.get(seat_number)
    if button:
        button.config(bg=seat_status[seat_number])


def handle_button_click(seat_number):
    global seat_status
    with lock:
        if seat_status[seat_number] == ALERT_COLOR or seat_status[seat_number] == 'red':
            seat_status[seat_number] = CONNECTED_COLOR
            update_button_color(seat_number)
            # 发送解除异常信号
            conn = seat_connections.get(seat_number)
            if conn:
                try:
                    send_tcp_message(conn, {
                        "type": "solved"
                    })
                    log_success(f"手动解除座位号{seat_number}的异常 (TCP)")
                except Exception as e:
                    log_error(f"发送TCP解除异常信号失败: {e}")
                    # 如果发送失败，说明连接可能已断开
                    seat_connected[seat_number] = False
                    seat_connections[seat_number] = None
                    seat_ips[seat_number] = None
                    seat_status[seat_number] = ALERT_COLOR
                    update_button_color(seat_number)
                    log_warning(f"座位号{seat_number}的TCP连接已断开")
            else:
                log_warning(f"座位号{seat_number}没有有效的连接，无法发送解除异常信号")
        elif seat_status[seat_number] == CONNECTED_COLOR or seat_status[seat_number] == 'green':
            # 断开连接
            conn = seat_connections.get(seat_number)
            if conn:
                try:
                    send_tcp_message(conn, {
                        "type": "disconnect",
                        "message": "Disconnected by monitor"
                    })
                    log_message(f"手动断开座位号{seat_number}的TCP连接")
                    # 更新状态
                    seat_connected[seat_number] = False
                    seat_status[seat_number] = ALERT_COLOR
                    seat_connections[seat_number] = None
                    seat_ips[seat_number] = None
                    update_button_color(seat_number)
                    # 关闭连接
                    try:
                        conn.close()
                    except Exception:
                        pass
                    # 从TCP客户端列表中移除
                    with tcp_lock:
                        if conn in tcp_clients:
                            tcp_clients.pop(conn, None)
                            tcp_buffer.pop(conn, None)
                except Exception as e:
                    log_error(f"发送TCP断开连接信号失败: {e}")
                    # 强制关闭连接
                    try:
                        conn.close()
                        seat_connected[seat_number] = False
                        seat_status[seat_number] = ALERT_COLOR
                        seat_connections[seat_number] = None
                        seat_ips[seat_number] = None
                        update_button_color(seat_number)
                        log_warning(f"强制关闭座位号{seat_number}的TCP连接")
                        # 从TCP客户端列表中移除
                        with tcp_lock:
                            if conn in tcp_clients:
                                tcp_clients.pop(conn, None)
                                tcp_buffer.pop(conn, None)
                    except Exception as close_e:
                        log_error(f"强制关闭TCP连接失败: {close_e}")
            else:
                log_warning(f"座位号{seat_number}没有有效的连接，可能已断开")
                # 确保状态正确
                seat_connected[seat_number] = False
                seat_status[seat_number] = ALERT_COLOR
                seat_connections[seat_number] = None
                seat_ips[seat_number] = None
                update_button_color(seat_number)


# 修改send_message函数
def send_message(message, seat_number=None):
    if seat_number:
        conn = seat_connections.get(seat_number)
        if conn:
            try:
                # 使用TCP发送消息
                send_tcp_message(conn, {
                    "type": "message",
                    "message": message
                })
            except Exception as e:
                log_message(f"发送消息到座位号{seat_number}失败: {e}")


# 改进心跳检测线程函数
def heartbeat_checker():
    """定期检查所有连接的心跳状态和数据接收状态"""
    while is_monitoring:
        try:
            current_time = time.time()
            disconnected_seats = []

            # 检查每个座位的心跳状态和数据接收状态
            for seat in seat_connected.keys():
                if seat_connected.get(seat, False):
                    # 获取最后一次心跳时间
                    last_time = last_heartbeat_time.get(seat, 0)
                    if last_time > 0:
                        time_since_last_heartbeat = current_time - last_time

                        # 检查是否超过心跳超时时间的一半（预警）
                        if time_since_last_heartbeat > HEARTBEAT_TIMEOUT / 2 and time_since_last_heartbeat <= HEARTBEAT_TIMEOUT:
                            # 每15秒只记录一次日志，避免日志过多
                            if int(time_since_last_heartbeat) % 15 == 0:
                                log_message(f"座位号{seat}心跳可能异常，已有{int(time_since_last_heartbeat)}秒未收到心跳")

                        # 超过超时时间，标记连接断开
                        if time_since_last_heartbeat > HEARTBEAT_TIMEOUT:
                            log_message(f"座位号{seat}心跳超时({int(time_since_last_heartbeat)}秒)，标记为断开")
                            disconnected_seats.append(seat)
                    
                    # 检查数据接收超时（超过3分钟没收到数据）
                    last_activity_time = seat_last_activity.get(seat, 0)
                    if last_activity_time > 0:
                        time_since_last_activity = current_time - last_activity_time
                        
                        # 检查是否超过数据超时时间的一半（预警）
                        if time_since_last_activity > DATA_TIMEOUT / 2 and time_since_last_activity <= DATA_TIMEOUT:
                            # 每30秒只记录一次日志，避免日志过多
                            if int(time_since_last_activity) % 30 == 0:
                                log_message(f"座位号{seat}数据接收可能异常，已有{int(time_since_last_activity)}秒未收到数据")
                        
                        # 超过数据超时时间，标记连接断开
                        if time_since_last_activity > DATA_TIMEOUT:
                            log_message(f"座位号{seat}数据接收超时({int(time_since_last_activity)}秒)，标记为断开")
                            disconnected_seats.append(seat)

            # 统一处理断开的连接
            for seat in disconnected_seats:
                with lock:
                    # 再次检查，确保在我们处理前没有收到新的心跳或数据
                    current_time = time.time()
                    last_time = last_heartbeat_time.get(seat, 0)
                    last_activity = seat_last_activity.get(seat, 0)
                    
                    # 如果心跳或数据已恢复，取消断开操作
                    if current_time - last_time <= HEARTBEAT_TIMEOUT or current_time - last_activity <= DATA_TIMEOUT:
                        log_message(f"座位号{seat}心跳或数据已恢复，取消断开操作")
                        continue

                    # 更新座位状态为红色（设备意外断开连接）
                    # 不清理连接信息，不关闭连接，等待收到新数据后恢复
                    seat_connected[seat] = False
                    seat_status[seat] = ALERT_COLOR

                    # 立即更新UI
                    root.after(0, lambda s=seat: update_button_color(s))
                    log_message(f"座位号{seat}连接断开，状态更新为红色，等待新数据恢复")

            # 休眠一段时间
            time.sleep(5)  # 每5秒检查一次，更频繁地检查心跳状态
        except Exception as e:
            log_message(f"心跳检测线程出错: {e}", "ERROR")
            time.sleep(5)  # 出错后等待一段时间再继续


# TCP服务器相关功能实现
def start_tcp_server(host, port):
    """启动TCP服务器"""
    global tcp_server_socket, tcp_running, tcp_clients, tcp_buffer, tcp_stop_event, tcp_server_thread
    
    # 检查是否已经在运行
    if tcp_running:
        log_message("TCP服务器已经在运行中")
        return True
    
    # 重置停止标志
    tcp_stop_event.clear()
    
    # 创建TCP服务器套接字
    try:
        tcp_server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        
        # 设置SO_REUSEADDR选项，以便服务器停止后可以立即重新绑定到同一端口
        # 这对于处理TIME_WAIT状态非常关键
        tcp_server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        
        # 绑定到指定的主机和端口
        tcp_server_socket.bind((host, int(port)))
        
        # 开始监听客户端连接
        tcp_server_socket.listen(5)
        
        # 设置为非阻塞模式
        tcp_server_socket.setblocking(False)
        
        # 重置全局客户端字典和缓冲区
        global tcp_clients, tcp_buffer
        tcp_clients = {}
        tcp_buffer = {}
        
        # 标记服务器为正在运行
        tcp_running = True
        
        # 启动TCP服务器线程
        tcp_server_thread = threading.Thread(target=tcp_server_loop, daemon=True)
        tcp_server_thread.start()
        
        # 启动心跳检查定时器
        try:
            root.after(1000, check_tcp_timeouts)
        except NameError:
            # 在命令行模式下，root变量不存在，使用线程代替
            def heartbeat_checker():
                while tcp_running:
                    time.sleep(1)
                    check_tcp_timeouts()
            heartbeat_thread = threading.Thread(target=heartbeat_checker, daemon=True)
            heartbeat_thread.start()
        
        log_message(f"TCP服务器已启动: {host}:{port}", "SUCCESS")
        return True
    except Exception as e:
        log_message(f"启动TCP服务器失败: {e}", "ERROR")
        if tcp_server_socket:
            try:
                tcp_server_socket.close()
            except:
                pass
            tcp_server_socket = None
        return False

def stop_tcp_server():
    """停止TCP服务器"""
    global tcp_server_socket, tcp_clients, tcp_running, tcp_stop_event

    if not tcp_running:
        log_message("TCP服务器未运行")
        return

    # 设置停止事件标志
    tcp_stop_event.set()
    log_message("已设置TCP服务器停止标志")

    # 首先，获取需要关闭的客户端连接列表，但不在持有锁的状态下执行关闭操作
    clients_to_close = []
    with tcp_lock:
        for client_socket, client_info in list(tcp_clients.items()):
            clients_to_close.append((client_socket, client_info))

    log_message(f"准备关闭 {len(clients_to_close)} 个TCP客户端连接")

    # 定义一个单独的函数来关闭客户端连接
    def close_clients():
        for client_socket, (ip, port, seat_number) in clients_to_close:
            try:
                # 设置短超时，防止阻塞
                client_socket.settimeout(0.5)

                # 在关闭前设置SO_LINGER选项，避免TIME_WAIT状态
                try:
                    import struct
                    # 创建linger结构体: l_onoff=1, l_linger=0
                    # 这将使close()立即返回，发送RST而不是FIN包，避免TIME_WAIT状态
                    linger_struct = struct.pack('ii', 1, 0)
                    client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger_struct)
                    log_message(f"已为客户端 {ip}:{port} 设置SO_LINGER选项", "INFO")
                except Exception as e:
                    log_message(f"设置SO_LINGER选项失败: {e}", "WARNING")

                # 尝试发送断开连接消息，但不等待响应
                if seat_number:
                    try:
                        send_tcp_message(client_socket, {
                            "type": "disconnect",
                            "message": "Server is shutting down"
                        })
                        log_message(f"已向TCP客户端 {ip}:{port} (座位号: {seat_number}) 发送断开连接消息")
                    except Exception:
                        pass

                # 关闭连接
                try:
                    client_socket.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass

                try:
                    client_socket.close()
                except Exception as e:
                    log_message(f"关闭客户端套接字时出错: {e}", "WARNING")

                # 从字典中移除
                with tcp_lock:
                    tcp_clients.pop(client_socket, None)
                    tcp_buffer.pop(client_socket, None)

                # 如果有座位号，更新座位状态
                if seat_number:
                    with lock:
                        seat_connected[seat_number] = False
                        seat_status[seat_number] = ALERT_COLOR
                        seat_connections[seat_number] = None
                        seat_ips[seat_number] = None
                        # 使用after确保在主线程中更新UI
                        root.after(0, lambda s=seat_number: update_button_color(s))

                log_message(f"已关闭TCP客户端连接: {ip}:{port}")
            except Exception as e:
                log_message(f"关闭TCP客户端连接时出错: {e}", "ERROR")

        # 在所有客户端关闭后关闭服务器套接字
        global tcp_server_socket
        if tcp_server_socket:
            try:
                # 对服务器套接字也设置SO_LINGER选项
                try:
                    import struct
                    linger_struct = struct.pack('ii', 1, 0)
                    tcp_server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger_struct)
                    log_message("已为服务器套接字设置SO_LINGER选项")
                except Exception as e:
                    log_message(f"设置服务器套接字SO_LINGER选项失败: {e}", "WARNING")
                    
                tcp_server_socket.close()
                log_message("已关闭TCP服务器套接字")
            except Exception as e:
                log_message(f"关闭TCP服务器套接字时出错: {e}", "ERROR")
            tcp_server_socket = None

        # 标记为非运行状态
        global tcp_running
        tcp_running = False
        log_message("TCP服务器已停止", "SUCCESS")

    # 在单独的线程中关闭客户端连接
    threading.Thread(target=close_clients, daemon=True).start()
    log_message("TCP服务器正在后台关闭所有连接")

def tcp_server_loop():
    """TCP服务器主循环"""
    global tcp_server_socket, tcp_clients, tcp_running, tcp_stop_event

    log_message("TCP服务器线程已启动")
    print("***** TCP服务器循环开始运行 *****")  # 添加明显的打印声明以确认循环是否运行
    
    # 添加循环保护计数和自动重启机制
    recovery_attempts = 0
    max_recovery_attempts = 5
    last_recovery_time = 0
    recovery_wait_time = 5  # 恢复等待时间(秒)

    heartbeat_check_interval = 10  # 每10秒检查一次心跳状态
    last_heartbeat_check = time.time()

    # 添加内存管理和资源清理定时器
    gc_interval = 120  # 每120秒进行一次垃圾回收
    last_gc_time = time.time()
    
    # 添加TIME_WAIT和CLOSE_WAIT状态检测时间间隔
    socket_state_check_interval = 60  # 每60秒检查一次socket状态
    last_socket_state_check = time.time()

    # 添加循环活跃标志，方便调试
    loop_alive_indicator = 0
    last_indicator_time = time.time()

    # 记录服务器启动时的IP和端口，用于可能的重建
    server_host = None
    server_port = None
    
    # 尝试获取当前服务器的IP和端口
    if tcp_server_socket:
        try:
            server_host, server_port = tcp_server_socket.getsockname()
            log_message(f"TCP服务器运行在 {server_host}:{server_port}")
        except:
            log_message("无法获取服务器地址信息", "WARNING")

    # 使用while True确保循环不会轻易退出
    while True:
        # 检查停止事件
        if tcp_stop_event.is_set():
            log_message("检测到TCP服务器停止事件，退出循环")
            break
            
        # 检查运行状态
        if not tcp_running:
            log_message("TCP服务器已设置为非运行状态，退出循环")
            break

        # 定期打印活跃指示器，用于调试
        current_time = time.time()
        if current_time - last_indicator_time >= 20:  # 每20秒显示一次
            loop_alive_indicator = (loop_alive_indicator + 1) % 10
            log_message(f"TCP服务器循环活跃指示: {loop_alive_indicator}")
            last_indicator_time = current_time
            print(f"***** TCP服务器循环活跃: {loop_alive_indicator} *****")  # 添加明显的打印以确认循环仍在运行
        
        # 定期执行垃圾回收，减少内存泄漏
        if current_time - last_gc_time >= gc_interval:
            try:
                import gc
                log_message("执行计划垃圾回收...")
                collected = gc.collect()
                log_message(f"垃圾回收完成，释放了 {collected} 个对象")
                last_gc_time = current_time
            except Exception as e:
                log_message(f"执行垃圾回收时出错: {e}", "ERROR")
        
        # 检查套接字状态，清理处于TIME_WAIT或CLOSE_WAIT状态的连接
        if current_time - last_socket_state_check >= socket_state_check_interval:
            try:
                log_message("开始检查套接字状态...")
                # 标记无效套接字以在持有锁之外关闭
                invalid_sockets = []
                with tcp_lock:
                    # 检查当前连接的有效性
                    for client_socket, (ip, port, seat_number) in list(tcp_clients.items()):
                        try:
                            # 尝试检查套接字状态 - 如果无效将抛出异常
                            if client_socket.fileno() == -1:
                                log_message(f"套接字 {ip}:{port} 已关闭但未清理", "WARNING")
                                invalid_sockets.append((client_socket, ip, port, seat_number))
                                continue
                                
                            # 检查最后活动时间，超过2分钟无活动视为可能的僵尸连接
                            last_activity = seat_last_activity.get(seat_number, 0) if seat_number else 0
                            if current_time - last_activity > 120:
                                log_message(f"套接字 {ip}:{port} (座位号: {seat_number}) 长时间无活动，准备清理", "WARNING")
                                invalid_sockets.append((client_socket, ip, port, seat_number))
                        except Exception:
                            invalid_sockets.append((client_socket, ip, port, seat_number))
                
                # 在持有锁之外关闭无效套接字
                for client_socket, ip, port, seat_number in invalid_sockets:
                    try:
                        # 设置SO_LINGER选项为立即关闭
                        try:
                            import struct
                            linger_struct = struct.pack('ii', 1, 0)
                            client_socket.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger_struct)
                        except:
                            pass
                            
                        # 关闭套接字
                        try:
                            client_socket.close()
                        except:
                            pass
                            
                        # 更新状态
                        with tcp_lock:
                            tcp_clients.pop(client_socket, None)
                            tcp_buffer.pop(client_socket, None)
                            
                        # 更新座位状态
                        if seat_number and seat_number in seat_connected:
                            with lock:
                                seat_connected[seat_number] = False
                                seat_status[seat_number] = ALERT_COLOR
                                seat_connections[seat_number] = None
                                seat_ips[seat_number] = None
                                root.after(0, lambda s=seat_number: update_button_color(s))
                                
                        log_message(f"已清理无效连接: {ip}:{port} (座位号: {seat_number})")
                    except Exception as e:
                        log_message(f"清理无效连接时出错: {e}", "ERROR")
                
                last_socket_state_check = current_time
            except Exception as e:
                log_message(f"检查套接字状态时出错: {e}", "ERROR")
        
        try:
            # 检查服务器套接字是否有效
            if not tcp_server_socket:
                # 尝试自动恢复服务器套接字
                if recovery_attempts < max_recovery_attempts:
                    current_time = time.time()
                    # 限制恢复尝试频率，避免过于频繁
                    if current_time - last_recovery_time > recovery_wait_time:
                        recovery_attempts += 1
                        last_recovery_time = current_time
                        log_message(f"尝试恢复TCP服务器套接字 (尝试 {recovery_attempts}/{max_recovery_attempts})", "WARNING")
                        
                        # 如果我们已经获取过服务器地址和端口，尝试重新创建服务器
                        if server_host and server_port:
                            try:
                                tcp_server_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                                tcp_server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                                tcp_server_socket.bind((server_host, server_port))
                                tcp_server_socket.listen(5)
                                tcp_server_socket.setblocking(False)
                                log_message(f"成功恢复TCP服务器套接字 {server_host}:{server_port}", "SUCCESS")
                                recovery_attempts = 0  # 重置恢复计数
                            except Exception as e:
                                log_message(f"恢复服务器套接字失败: {e}", "ERROR")
                        else:
                            log_message("无法恢复服务器套接字: 未知原始服务器地址", "ERROR")
                    else:
                        # 等待一段时间再尝试
                        time.sleep(1)
                        continue
                else:
                    log_message("已达到最大恢复尝试次数，TCP服务器循环即将退出", "ERROR")
                    break
                
            # 准备select监听列表
            read_sockets = [tcp_server_socket]
            write_sockets = []
            error_sockets = [tcp_server_socket]
            
            # 添加客户端套接字到监听列表
            invalid_sockets = []
            with tcp_lock:
                for client_socket in tcp_clients.keys():
                    # 检查套接字是否有效
                    try:
                        if client_socket.fileno() != -1:
                            read_sockets.append(client_socket)
                            error_sockets.append(client_socket)
                        else:
                            invalid_sockets.append(client_socket)
                    except Exception:
                        invalid_sockets.append(client_socket)
            
            # 关闭无效套接字
            for sock in invalid_sockets:
                log_message("发现无效套接字，正在清理...", "WARNING")
                ip, port, seat_number = tcp_clients.get(sock, (None, None, None))

                # 立即更新UI状态
                if seat_number:
                    with lock:
                        seat_connected[seat_number] = False
                        seat_status[seat_number] = ALERT_COLOR
                        seat_connections[seat_number] = None
                        seat_ips[seat_number] = None
                        # 使用root.after确保在主线程中更新UI
                        root.after(0, lambda s=seat_number: update_button_color(s))

                close_tcp_client(sock, forced=True)
                
                # 如果所有套接字都无效，短暂休眠后继续循环
                if len(invalid_sockets) == len(tcp_clients):
                    time.sleep(0.5)
                    continue
            
            # 使用select监听，超时设置为1秒
            readable, writable, exceptional = select.select(read_sockets, write_sockets, error_sockets, 1.0)
            
            # 处理可读套接字
            for sock in readable:
                # 如果是服务器套接字，表示有新连接
                if sock is tcp_server_socket:
                    try:
                        client_socket, address = tcp_server_socket.accept()
                        log_message(f"收到新的TCP连接: {address[0]}:{address[1]}")
                        
                        # 不设置客户端套接字为非阻塞模式，让handle_tcp_client线程处理初始化消息
                        # handle_tcp_client线程会在初始化完成后将socket设置为非阻塞模式
                        # client_socket.setblocking(False)  # 注释掉，让handle_tcp_client线程处理
                        
                        # 存储客户端信息，但暂不分配座位号
                        with tcp_lock:
                            tcp_clients[client_socket] = (address[0], address[1], None)
                            tcp_buffer[client_socket] = ""
                        
                        # 记录等待初始化状态
                        log_message(f"等待客户端 {address[0]}:{address[1]} 发送初始化消息...")
                        
                        # 启动专门的客户端处理线程
                        client_thread = threading.Thread(
                            target=handle_tcp_client, 
                            args=(client_socket, address),
                            daemon=True,
                            name=f"TCP客户端处理-{address[0]}:{address[1]}"
                        )
                        client_thread.start()
                    except socket.error as e:
                        if tcp_stop_event.is_set():
                            # 如果是因为停止服务器而导致的错误，不将其视为异常
                            log_message("TCP服务器正在停止，不再接受新连接")
                            break
                        log_message(f"接受新TCP连接时出错: {e}", "ERROR")
                        continue
                # 客户端套接字
                else:
                    # 获取客户端信息
                    client_info = tcp_clients.get(sock, (None, None, None))
                    ip, port, seat_number = client_info
                    
                    # 如果座位号为None，说明客户端还在初始化阶段
                    # 不在主循环中处理，让handle_tcp_client线程处理
                    if seat_number is None:
                        # 跳过，让handle_tcp_client线程处理初始化消息
                        continue
                    
                    try:
                        handle_tcp_data(sock)
                    except Exception as e:
                        log_message(f"处理客户端数据时出错: {e}", "ERROR")
                        # 发生错误时关闭连接
                        close_tcp_client(sock)
            
            # 处理异常套接字
            for sock in exceptional:
                if sock is not tcp_server_socket:  # 不处理服务器套接字的异常
                    ip, port, seat_number = tcp_clients.get(sock, (None, None, None))
                    log_message(f"TCP连接出现异常: {ip}:{port}", "WARNING")
                    close_tcp_client(sock)
            
            # 定期检查超时连接
            if current_time - last_heartbeat_check > heartbeat_check_interval:
                last_heartbeat_check = current_time
                check_tcp_timeouts()
            
            # 短暂休眠，防止CPU占用过高
            time.sleep(0.01)
        
        except Exception as e:
            if tcp_stop_event.is_set():
                # 如果是因为停止服务器而导致的错误，不将其视为异常
                log_message("TCP服务器正在停止，退出服务器循环")
                break
                
            log_message(f"TCP服务器循环出错: {e}", "ERROR")
            # 打印更详细的堆栈
            import traceback
            error_details = traceback.format_exc()
            log_message(f"错误详情: {error_details}", "ERROR")
            
            # 处理错误后短暂休眠
            time.sleep(1)
    
    log_message("TCP服务器线程已结束")
    print("***** TCP服务器循环已退出 *****")

def close_tcp_client(client_socket, forced=False):
    """关闭TCP客户端连接并清理资源

    参数:
        client_socket: 要关闭的客户端套接字
        forced: 是否强制关闭，即使是重要连接也关闭
    """
    try:
        # 如果套接字已经在tcp_clients中
        if client_socket in tcp_clients:
            # 获取客户端信息，并从字典中移除
            ip, port, seat_number = tcp_clients.pop(client_socket, (None, None, None))

            # 从缓冲区字典中移除
            tcp_buffer.pop(client_socket, None)

            # 设置短超时，避免阻塞
            try:
                client_socket.settimeout(0.5)  # 设置0.5秒超时
            except Exception:
                pass

            # 更新座位状态为红色（设备意外断开连接）
            # 不清理连接信息，等待收到新数据后恢复
            if seat_number:
                with lock:
                    seat_connected[seat_number] = False
                    seat_status[seat_number] = ALERT_COLOR
                    # 使用after确保在主线程中更新UI
                    root.after(0, lambda s=seat_number: update_button_color(s))

                log_message(f"座位号{seat_number}连接断开，状态更新为红色，等待新数据恢复")

            # 关闭套接字 - 非阻塞方式处理可能的错误
            # 先尝试关闭数据流
            try:
                client_socket.shutdown(socket.SHUT_RDWR)
            except (socket.error, OSError, AttributeError):
                # 忽略已关闭套接字的错误
                pass

            # 然后关闭套接字
            try:
                client_socket.close()
            except (socket.error, OSError, AttributeError):
                # 忽略已关闭套接字的错误
                pass

            log_message(f"已关闭TCP客户端连接: {ip}:{port} {'(座位号: ' + seat_number + ')' if seat_number else ''}")
            return True

        # 如果套接字不在字典中，但仍然有效，尝试关闭它
        else:
            try:
                # 设置短超时，避免阻塞
                try:
                    client_socket.settimeout(0.5)  # 设置0.5秒超时
                except Exception:
                    pass

                # 尝试找到对应的座位号
                seat_to_update = None
                for seat, conn in seat_connections.items():
                    if conn == client_socket:
                        seat_to_update = seat
                        break

                if seat_to_update:
                    # 更新座位状态为红色（设备意外断开连接）
                    # 不清理连接信息，等待收到新数据后恢复
                    with lock:
                        seat_connected[seat_to_update] = False
                        seat_status[seat_to_update] = ALERT_COLOR
                        # 使用after确保在主线程中更新UI
                        root.after(0, lambda s=seat_to_update: update_button_color(s))
                    log_message(f"座位号{seat_to_update}连接断开，状态更新为红色，等待新数据恢复")

                # 先尝试关闭数据流
                try:
                    client_socket.shutdown(socket.SHUT_RDWR)
                except (socket.error, OSError, AttributeError):
                    # 忽略已关闭套接字的错误
                    pass

                # 然后关闭套接字
                try:
                    client_socket.close()
                except (socket.error, OSError, AttributeError):
                    # 忽略已关闭套接字的错误
                    pass

                log_message("已关闭未记录的TCP客户端连接")
                return True
            except Exception as e:
                log_message(f"关闭未记录TCP客户端时出错: {e}", "WARNING")
                return False

    except Exception as e:
        log_message(f"关闭TCP客户端时出错: {e}", "ERROR")
        # 确保最后总是尝试关闭socket
        try:
            if client_socket:
                client_socket.close()
        except:
            pass
        return False

def check_tcp_timeouts():
    """检查超时的TCP连接"""
    current_time = time.time()
    timeout_clients = []
    warning_threshold = HEARTBEAT_TIMEOUT * 0.5  # 警告阈值为超时时间的一半

    # 使用线程锁保护对共享资源的访问
    with tcp_lock:
        for client_socket, (ip, port, seat_number) in list(tcp_clients.items()):
            if seat_number:
                # 检查心跳超时
                last_time = last_heartbeat_time.get(seat_number, 0)
                if last_time > 0:
                    time_since_last_heartbeat = current_time - last_time

                    # 如果超过警告阈值但未达到超时，记录警告日志
                    if warning_threshold < time_since_last_heartbeat <= HEARTBEAT_TIMEOUT:
                        # 每10秒只记录一次警告，避免日志过多
                        if int(time_since_last_heartbeat) % 10 == 0:
                            log_message(f"警告：TCP客户端 {ip}:{port} (座位号: {seat_number}) 心跳接近超时，已有{int(time_since_last_heartbeat)}秒未收到心跳", "WARNING")
                            # 尝试重新发送心跳确认，也许客户端没收到
                            retry_heartbeat_to_client(client_socket, seat_number)

                    # 如果超过超时时间，标记为需要处理
                    elif time_since_last_heartbeat > HEARTBEAT_TIMEOUT:
                        # 再次检查，避免在我们处理的过程中刚好收到新的心跳
                        with lock:
                            updated_last_time = last_heartbeat_time.get(seat_number, 0)
                            if current_time - updated_last_time > HEARTBEAT_TIMEOUT:
                                log_message(f"TCP客户端心跳超时 - IP: {ip}:{port}, 座位号: {seat_number}, 已有{int(time_since_last_heartbeat)}秒未收到心跳", "WARNING")
                                timeout_clients.append((client_socket, ip, port, seat_number))

    # 关闭超时的连接 - 在循环外处理，避免长时间持有锁
    for client_socket, ip, port, seat_number in timeout_clients:
        try:
            # 先尝试一次心跳确认，也许客户端还活着
            try:
                # 设置为阻塞模式确保消息发送
                client_socket.setblocking(True)
                client_socket.settimeout(1.0)
                success = send_tcp_message(client_socket, {
                    "type": "heartbeat_ack"
                })
                client_socket.setblocking(False)

                if success:
                    log_message(f"在超时前最后尝试向客户端 {ip}:{port} 发送心跳确认", "INFO")

                    # 给客户端一次额外的机会响应，延迟一秒
                    time.sleep(1)

                    # 再次检查心跳状态
                    current_time = time.time()
                    updated_last_time = last_heartbeat_time.get(seat_number, 0)
                    if current_time - updated_last_time < 5:  # 如果最近5秒内有心跳更新
                        log_message(f"客户端 {ip}:{port} 响应了最后的心跳尝试，保持连接", "SUCCESS")
                        continue  # 跳过后续的断开连接操作
            except Exception as e:
                log_message(f"最后尝试心跳确认失败: {e}", "WARNING")
                # 恢复非阻塞模式
                try:
                    client_socket.setblocking(False)
                except:
                    pass

            # 发送超时消息
            try:
                client_socket.settimeout(1.0)  # 设置1秒超时
                send_tcp_message(client_socket, {
                    "type": "timeout",
                    "message": "Connection timed out due to no heartbeat"
                })
                log_message(f"已向座位{seat_number} (IP: {ip}:{port})发送连接超时通知")
            except Exception as e:
                log_message(f"发送超时消息到座位{seat_number}失败: {e}", "WARNING")

            # 更新UI状态为断开连接，使用非阻塞方式
            # 不清理连接信息，等待收到新数据后恢复
            with lock:
                seat_connected[seat_number] = False
                seat_status[seat_number] = ALERT_COLOR
                # 使用after确保在主线程中更新UI
                root.after(0, lambda s=seat_number: update_button_color(s))

            # 关闭连接 - 使用专用函数进行完整清理
            close_tcp_client(client_socket, forced=True)

        except Exception as e:
            log_message(f"处理超时客户端时出错: {e}", "ERROR")
            # 确保连接被关闭
            try:
                close_tcp_client(client_socket, forced=True)
            except:
                pass

def extract_messages_from_buffer(client_socket):
    """从缓冲区中提取完整的消息"""
    messages = []

    with tcp_lock:
        if client_socket not in tcp_buffer:
            return messages

        buffer = tcp_buffer[client_socket]

        # 处理所有完整的消息
        while '#' in buffer:
            # 提取一条完整消息
            message_end = buffer.find('#')
            full_message = buffer[:message_end]
            buffer = buffer[message_end + 1:]

            # 处理消息
            try:
                # 检查消息格式是否正确
                if ':' in full_message:
                    length_str, json_str = full_message.split(':', 1)
                    # 检查长度是否匹配
                    try:
                        expected_length = int(length_str)
                        if len(json_str) == expected_length:
                            # 添加到结果列表
                            messages.append(json_str)
                        else:
                            log_message(f"TCP消息长度不匹配: 预期{expected_length}，实际{len(json_str)}，内容: {full_message[:100]}", "WARNING")
                            # 丢弃不匹配的消息，清空缓冲区防止后续影响
                            buffer = ""  # 注意：这里buffer是局部变量，需要实际修改tcp_buffer中的值
                    except ValueError:
                        log_message(f"无效的TCP消息长度前缀: {length_str}", "WARNING")
                else:
                    log_message(f"无效的TCP消息格式: {full_message}", "WARNING")
            except Exception as e:
                log_message(f"处理TCP消息时出错: {e}", "ERROR")

        # 更新缓冲区
        tcp_buffer[client_socket] = buffer

    return messages

def retry_heartbeat_to_client(client_socket, seat_number):
    """重试向客户端发送心跳确认
    
    参数:
        client_socket: 客户端套接字
        seat_number: 座位号
    """
    try:
        # 首先检查连接是否有效
        if client_socket not in tcp_clients:
            log_message(f"客户端套接字不存在，无法重试心跳", "WARNING")
            return False
            
        # 获取客户端信息
        ip, port, _ = tcp_clients.get(client_socket, (None, None, None))
        
        # 尝试发送心跳确认
        success = send_tcp_message(client_socket, {
            "type": "heartbeat_request",
            "message": "Please respond with heartbeat"
        })
        
        if success:
            log_message(f"已向座位号 {seat_number} (IP: {ip}:{port}) 发送心跳请求", "INFO")
            return True
        else:
            log_message(f"向座位号 {seat_number} 发送心跳请求失败", "WARNING")
            return False
            
    except Exception as e:
        log_message(f"重试心跳时出错: {e}", "ERROR")
        return False

def send_tcp_message(client_socket, message_dict):
    """发送TCP消息到客户端"""
    try:
        # 将消息字典转换为JSON字符串
        json_str = json.dumps(message_dict)
        # 构造完整消息格式: "长度:JSON内容#"
        message = f"{len(json_str)}:{json_str}#"
        
        # 发送消息
        client_socket.sendall(message.encode('utf-8'))
        
        log_message(f"已发送消息: {message_dict.get('type')}", "DEBUG")
        return True
    except socket.timeout:
        log_message(f"发送消息超时: {message_dict.get('type')}", "ERROR")
        return False
    except Exception as e:
        log_message(f"发送消息时出错: {e}", "ERROR")
        return False

def handle_tcp_client(client_socket, address):
    """处理TCP客户端连接的专用线程"""
    ip, port = address
    log_message(f"TCP客户端处理线程已启动 - IP: {ip}:{port}")
    
    try:
        # 设置为阻塞模式，设置超时
        client_socket.setblocking(True)
        client_socket.settimeout(30.0)
        
        # 等待初始化消息
        log_message(f"等待TCP客户端 {ip}:{port} 发送初始化消息...")
        
        start_time = time.time()
        max_wait_time = 60
        seat_number = None
        init_received = False
        
        buffer = b""
        
        while time.time() - start_time < max_wait_time and not init_received:
            try:
                # 接收数据
                data = client_socket.recv(4096)
                if not data:
                    log_message(f"TCP客户端 {ip}:{port} 在初始化前断开连接")
                    break
                
                buffer += data

                
                # 处理完整消息
                while b'#' in buffer:
                    # 提取一条完整消息
                    message_bytes, buffer = buffer.split(b'#', 1)
                    
                    try:
                        # 解析消息: 长度:JSON
                        if b':' in message_bytes:
                            length_str, json_bytes = message_bytes.split(b':', 1)
                            length = int(length_str.decode('utf-8'))
                            
                            if len(json_bytes) == length:
                                json_str = json_bytes.decode('utf-8')
                                message_dict = json.loads(json_str)
                                
                                log_message(f"收到完整消息: {message_dict}", "DEBUG")
                                
                                # 检查是否为初始化消息
                                if message_dict.get('type') in ['init', 'reconnect']:
                                    seat_number = message_dict.get('seat_number')
                                    student_id = message_dict.get('student_id')
                                    
                                    if seat_number:
                                        log_message(f"收到初始化消息，座位号: {seat_number}, 学号: {student_id}")
                                        
                                        # 验证座位号
                                        if not str(seat_number).isdigit():
                                            log_message(f"无效的座位号格式: {seat_number}", "ERROR")
                                            send_tcp_message(client_socket, {
                                                "type": "error",
                                                "message": "Invalid seat number format"
                                            })
                                            continue
                                        
                                        seat_num_int = int(seat_number)
                                        if seat_num_int < 1 or seat_num_int > 40:
                                            log_message(f"座位号超出范围: {seat_number}", "ERROR")
                                            send_tcp_message(client_socket, {
                                                "type": "error",
                                                "message": "Seat number out of range (1-40)"
                                            })
                                            continue
                                        
                                        seat_number_str = str(seat_number)
                                        
                                        # 更新客户端信息
                                        with tcp_lock:
                                            tcp_clients[client_socket] = (ip, port, seat_number_str)
                                        
                                        # 更新UI状态
                                        with lock:
                                            # 检查重复连接
                                            if seat_connected.get(seat_number_str, False):
                                                existing_conn = seat_connections.get(seat_number_str)
                                                if existing_conn and existing_conn != client_socket:
                                                    log_message(f"座位号 {seat_number} 已有连接，关闭旧连接", "WARNING")
                                                    close_tcp_client(existing_conn, forced=True)
                                            
                                            seat_connected[seat_number_str] = True
                                            seat_status[seat_number_str] = CONNECTED_COLOR
                                            seat_connections[seat_number_str] = client_socket
                                            seat_ips[seat_number_str] = f"{ip}:{port}"
                                            last_heartbeat_time[seat_number_str] = time.time()
                                            seat_last_activity[seat_number_str] = time.time()
                                            
                                            # 建立座位号和学号的映射关系
                                            if student_id:
                                                seat_to_student_id[seat_number_str] = student_id
                                                student_id_to_seat[student_id] = seat_number_str
                                                log_message(f"建立映射: 座位号 {seat_number_str} -> 学号 {student_id}")
                                        
                                        # 更新UI - 在锁外面调用，确保UI更新能够立即执行
                                        root.after(0, lambda s=seat_number_str: update_button_color(s))
                                        
                                        # 发送连接确认
                                        response = {
                                            "type": "connected",
                                            "seat_number": seat_number,
                                            "message": "Connection established"
                                        }
                                        send_tcp_message(client_socket, response)
                                        log_message(f"已发送连接确认到座位号 {seat_number}", "SUCCESS")
                                        
                                        init_received = True
                                        break
                            else:
                                log_message(f"消息长度不匹配: 期望{length}，实际{len(json_bytes)}", "WARNING")
                        else:
                            log_message(f"无效的消息格式，缺少冒号: {message_bytes}", "WARNING")
                    
                    except (ValueError, json.JSONDecodeError) as e:
                        log_message(f"解析消息失败: {e}", "ERROR")
                    except Exception as e:
                        log_message(f"处理消息时出错: {e}", "ERROR")
                
                if init_received:
                    break
                    
            except socket.timeout:
                log_message(f"等待初始化消息超时: {ip}:{port}", "WARNING")
                break
            except Exception as e:
                log_message(f"接收数据时出错: {e}", "ERROR")
                break
        
        # 如果没有收到初始化消息，关闭连接
        if not init_received:
            log_message(f"客户端 {ip}:{port} 未发送有效的初始化消息，关闭连接", "WARNING")
            close_tcp_client(client_socket)
            return
        
        # 将本地buffer中残留的数据转移到全局tcp_buffer，避免后续消息丢失
        if buffer:
            with tcp_lock:
                if client_socket in tcp_buffer:
                    tcp_buffer[client_socket] += buffer.decode('utf-8', errors='ignore')
                else:
                    tcp_buffer[client_socket] = buffer.decode('utf-8', errors='ignore')
            log_message(f"客户端 {ip}:{port} (座位号: {seat_number}) 初始化完成，已转移残留缓冲数据({len(buffer)}字节)")

        # 设置为非阻塞模式，让tcp_server_loop的主循环处理后续消息
        client_socket.setblocking(False)

        # 初始化完成，退出线程，让tcp_server_loop的主循环处理后续消息
        log_message(f"客户端 {ip}:{port} (座位号: {seat_number}) 初始化完成，退出处理线程")
        return
    
    except Exception as e:
        log_message(f"处理TCP客户端 {ip}:{port} 时出错: {e}", "ERROR")
        close_tcp_client(client_socket)



def start_http_server():
    global flask_server, http_running

    if http_running:
        log_message("HTTP服务器已经在运行中")
        return True

    try:
        flask_server = FlaskServerThread()
        flask_server.daemon = True
        flask_server.start()

        http_running = True

        log_message(f"Flask HTTP服务器已启动，端口: {http_server_port}", "SUCCESS")

        return True

    except Exception as e:
        log_message(f"启动Flask服务器失败: {e}", "ERROR")
        http_running = False
        return False

def stop_http_server():
    global flask_server, http_running

    if not http_running:
        log_message("HTTP服务器未运行")
        return

    try:
        if flask_server:
            flask_server.shutdown()

        http_running = False

        log_message("Flask HTTP服务器已停止", "SUCCESS")

    except Exception as e:
        log_message(f"停止HTTP服务器失败: {e}", "ERROR")





# 修改handle_tcp_data函数，添加对生理数据消息的处理
# 注意：这里直接修改了handle_tcp_data函数，添加了对生理数据消息的处理逻辑
# 原始函数已被替换为包含生理数据处理的版本

# 存储生理数据的函数
def store_physiological_data(seat_number, data):
    """存储学生的生理数据，保留最新的60条数据
    
    参数:
        seat_number: 座位号
        data: 生理数据字典
    """
    with physiological_data_lock:
        # 如果该座位还没有数据，初始化一个空列表
        if seat_number not in student_physiological_data:
            student_physiological_data[seat_number] = []
        
        # 添加新数据到列表开头（最新的在前面）
        student_physiological_data[seat_number].insert(0, data)
        
        # 只保留最新的60条数据
        student_physiological_data[seat_number] = student_physiological_data[seat_number][:DATA_RETENTION_COUNT]
        
        # 对于TTLCache，需要重新设置值以更新TTL
        if HAS_CACHETOOLS:
            student_physiological_data[seat_number] = student_physiological_data[seat_number]
    
    log_message(f"已存储座位号{seat_number}的生理数据，当前存储{len(student_physiological_data.get(seat_number, []))}条")

# 处理从客户端接收到的生理数据
def handle_physiological_data(seat_number, data):
    """处理从客户端接收到的生理数据
    
    参数:
        seat_number: 座位号
        data: 生理数据字典
    """
    # 存储生理数据
    store_physiological_data(seat_number, data)
    # 检测设备佩戴异常
    check_device_wearing_status(seat_number)

def check_device_wearing_status(seat_number):
    """检查设备佩戴状态：收到数据时恢复因超时变红的座位状态

    参数:
        seat_number: 座位号
    """
    global seat_status, seat_connected

    current_status = seat_status.get(seat_number)

    # 更新活动时间（收到数据就更新）
    with lock:
        seat_last_activity[seat_number] = time.time()

    # 如果当前是红色状态（因为数据超时或心跳超时），收到数据后立即恢复为绿色
    if current_status == ALERT_COLOR:
        # 获取最后一次心跳时间，判断是否是因为心跳/数据超时导致的红色
        last_time = last_heartbeat_time.get(seat_number, 0)

        # 如果有心跳，说明连接正常，恢复为绿色
        if last_time > 0:
            log_message(f"座位号 {seat_number} 收到数据，状态恢复为绿色", "SUCCESS")
            with lock:
                seat_status[seat_number] = CONNECTED_COLOR
                seat_connected[seat_number] = True
            root.after(0, lambda s=seat_number: update_button_color(s))
            return

    # 如果座位未连接，不需要进行后续检测
    if not seat_connected.get(seat_number, False):
        return

# 修改后的handle_tcp_data函数，添加了对生理数据消息的处理
def handle_tcp_data(client_socket):
    """处理从客户端接收到的TCP数据"""
    # 检查套接字是否在客户端字典中
    if client_socket not in tcp_clients:
        log_message(f"未知的客户端套接字，无法处理数据", "ERROR")
        # 关闭无效套接字
        try:
            client_socket.close()
        except:
            pass
        return

    try:
        # 获取客户端信息
        ip, port, seat_number = tcp_clients.get(client_socket, (None, None, None))
        
        # 检查套接字是否有效
        if client_socket.fileno() == -1:
            log_message(f"套接字 {ip}:{port} 已关闭", "WARNING")
            close_tcp_client(client_socket)
            return
            
        # 非阻塞接收数据
        data = client_socket.recv(4096)

        if not data:
            # 如果没有数据，说明连接已关闭
            log_message(f"客户端 {ip}:{port} (座位号: {seat_number}) 连接已关闭", "WARNING")
            # 关闭客户端连接
            close_tcp_client(client_socket)
            return

        # 解码数据
        data_str = data.decode('utf-8', errors='ignore')

        # 添加到缓冲区
        with tcp_lock:
            tcp_buffer[client_socket] += data_str

        # 提取并处理完整消息
        messages = extract_messages_from_buffer(client_socket)

        for message in messages:
            try:
                # 解析消息
                message_dict = json.loads(message)
                message_type = message_dict.get('type')

                # 处理不同类型的消息
                if message_type == "heartbeat":
                    # 收到心跳消息，更新最后心跳时间
                    log_message(f"收到座位号 {seat_number} 的心跳消息", "DEBUG")
                    if seat_number:
                        with lock:
                            last_heartbeat_time[str(seat_number)] = time.time()
                            seat_last_activity[str(seat_number)] = time.time()  # 新增：更新活动时间
                    # 发送心跳响应
                    send_tcp_message(client_socket, {
                        "type": "heartbeat_ack"
                    })
                
                elif message_type == "needhelp":
                    # 学生请求帮助
                    if seat_number:
                        log_message(f"座位号 {seat_number} 请求帮助!", "ALERT")
                        
                        # 更新UI状态
                        with lock:
                            seat_status[str(seat_number)] = ALERT_COLOR
                            # 使用root.after确保在主线程中更新UI
                            root.after(0, lambda s=str(seat_number): update_button_color(s))
                        
                        # 发送确认
                        send_tcp_message(client_socket, {
                            "type": "ack",
                            "message": "Alert received"
                        })
                
                elif message_type == "normal":
                    # 状态恢复正常
                    if seat_number:
                        log_message(f"座位号 {seat_number} 状态恢复正常", "SUCCESS")
                        
                        # 更新UI状态
                        with lock:
                            seat_status[str(seat_number)] = CONNECTED_COLOR
                            seat_last_activity[str(seat_number)] = time.time()  # 新增
                        # 使用root.after确保在主线程中更新UI
                        root.after(0, lambda s=str(seat_number): update_button_color(s))
                        
                        # 发送确认
                        send_tcp_message(client_socket, {
                            "type": "ack",
                            "message": "Normal status acknowledged"
                        })
                
                elif message_type == "device_status":
                    # 采集端上报的设备连接状态（手环本体断开/重新连接）
                    if seat_number:
                        seat_str = str(seat_number)
                        dev_status = message_dict.get('status')
                        dev_time = message_dict.get('timestamp', time.strftime('%Y-%m-%d %H:%M:%S'))

                        with lock:
                            if dev_status == 'disconnected':
                                # 设备断开：座位变红并备注
                                seat_status[seat_str] = ALERT_COLOR
                                seat_device_remark[seat_str] = {"text": "设备断开", "time": dev_time}
                                log_message(f"座位号 {seat_str} 设备断开({dev_time})，状态更新为红色", "WARNING")
                            elif dev_status == 'connected':
                                # 设备重新连接：座位变绿并备注
                                seat_status[seat_str] = CONNECTED_COLOR
                                seat_device_remark[seat_str] = {"text": "设备连接", "time": dev_time}
                                seat_last_activity[seat_str] = time.time()
                                log_message(f"座位号 {seat_str} 设备重新连接({dev_time})，状态更新为绿色", "SUCCESS")

                        # 使用root.after确保在主线程中更新UI（网页版为无操作）
                        root.after(0, lambda s=seat_str: update_button_color(s))

                        # 发送确认
                        send_tcp_message(client_socket, {
                            "type": "ack",
                            "message": "Device status received"
                        })

                elif message_type == "disconnect":
                    # 客户端请求断开连接
                    log_message(f"客户端 {ip}:{port} (座位号: {seat_number}) 请求断开连接")
                    
                    # 发送确认
                    send_tcp_message(client_socket, {
                        "type": "disconnect_ack",
                        "message": "Disconnect acknowledged"
                    })
                    
                    # 关闭连接
                    close_tcp_client(client_socket)
                    return
                
                elif message_type == "reconnect":
                    # 客户端重连消息 - 这种情况应该在handle_tcp_client中处理
                    log_message(f"收到重连消息，但应该在初始化阶段处理，忽略", "WARNING")
                
                elif message_type == "physiological_data":
                    # 生理数据消息（单条数据）
                    if seat_number:
                        log_message(f"收到座位号 {seat_number} 的生理数据", "DEBUG")
                        # 提取生理数据和时间戳
                        physiological_data = message_dict.get('data', {})
                        timestamp = message_dict.get('timestamp', time.time())
                        
                        # 将时间戳添加到数据中
                        physiological_data['timestamp'] = timestamp
                        
                        # 处理生理数据
                        handle_physiological_data(str(seat_number), physiological_data)
                        
                        # 发送确认
                        send_tcp_message(client_socket, {
                            "type": "ack",
                            "message": "Physiological data received"
                        })
                
                elif message_type == "physiological_data_batch":
                    # 生理数据消息（批量数据，60条）
                    if seat_number:
                        # 提取批量生理数据
                        batch_data = message_dict.get('data', [])
                        timestamp = message_dict.get('timestamp', time.time())
                        data_count = message_dict.get('count', len(batch_data))
                        
                        log_message(f"收到座位号 {seat_number} 的批量生理数据，共 {data_count} 条", "INFO")
                        
                        # 确保座位号类型一致（转换为字符串）
                        seat_str = str(seat_number)
                        
                        # 批量处理生理数据
                        with physiological_data_lock:
                            if seat_str not in student_physiological_data:
                                student_physiological_data[seat_str] = []
                            
                            # 将批量数据添加到列表开头（最新的在前面）
                            for data_item in batch_data:
                                # 为每条数据添加时间戳
                                data_item['timestamp'] = timestamp
                                data_item['receive_time'] = time.strftime('%Y-%m-%d %H:%M:%S')
                                student_physiological_data[seat_str].insert(0, data_item)
                            
                            # 只保留最新的60条数据
                            student_physiological_data[seat_str] = student_physiological_data[seat_str][:DATA_RETENTION_COUNT]
                            
                            # 对于TTLCache，需要重新设置值以更新TTL
                            if HAS_CACHETOOLS:
                                student_physiological_data[seat_str] = student_physiological_data[seat_str]
                        
                        log_message(f"座位号 {seat_str} 的批量数据已存储，当前共 {len(student_physiological_data[seat_str])} 条", "INFO")
                        
                        # 检测设备佩戴状态
                        check_device_wearing_status(seat_str)
                        
                        # 发送确认
                        send_tcp_message(client_socket, {
                            "type": "ack",
                            "message": f"Batch physiological data received: {data_count} items"
                        })
                
                else:
                    # 未知消息类型
                    log_message(f"收到未知类型的消息: {message_type}", "WARNING")
            
            except json.JSONDecodeError as e:
                log_message(f"解析消息失败: {e}", "ERROR")
            
            except Exception as e:
                log_message(f"处理消息时出错: {e}", "ERROR")
    
    except socket.error as e:
        if "远程主机强迫关闭了一个现有的连接" in str(e) or "Connection reset" in str(e):
            log_message(f"客户端 {ip}:{port} (座位号: {seat_number}) 意外断开连接", "WARNING")
        else:
            log_message(f"处理客户端 {ip}:{port} (座位号: {seat_number}) 数据时出错: {e}", "ERROR")
        
        # 关闭客户端连接
        close_tcp_client(client_socket)
    
    except Exception as e:
        log_message(f"处理客户端 {ip}:{port} (座位号: {seat_number}) 数据时出现未知错误: {e}", "ERROR")
        # 关闭客户端连接
        close_tcp_client(client_socket)

def on_closing():
    """退出程序前清理"""
    global is_monitoring
    if is_monitoring or tcp_running:
        end_monitor_web()
    stop_http_server()
    log_message("已退出", "SUCCESS")
    sys.exit(0)


# ======================
# 程序启动入口（网页版）
# ======================
def main():
    """网页版监控端主入口：启动 HTTP 服务 → 尝试自动启动 TCP → 等待 Ctrl+C"""
    global config_host, config_port

    log_message("=" * 50, "SUCCESS")
    log_message("手环数据监控系统（网页版）启动中...", "SUCCESS")
    log_message("=" * 50, "SUCCESS")

    # 读取监控端专用配置（网页端口等，需在启动HTTP服务器前读取）
    read_http_port()
    # 读取配置
    host, port = read_config()
    if host and port:
        config_host, config_port = host, port
        log_message(f"已加载配置: monitor_ip={host}, monitor_port={port}")
    else:
        log_message("未找到有效配置文件，请通过网页端配置或在 monitor_config.ini 中设置", "WARNING")

    # 启动 HTTP(Flask) 服务器，让用户能访问网页
    http_success = start_http_server()
    if not http_success:
        log_message("HTTP(Flask) 服务器启动失败，程序退出", "ERROR")
        sys.exit(1)

    log_message(f"HTTP(Flask) 服务器已启动，访问 http://localhost:{http_server_port}/")

    # 如果有配置，自动启动 TCP 服务器
    if config_host and config_port:
        log_message("检测到配置，自动启动 TCP 服务器...")
        start_monitor_web()
    else:
        log_message("未配置 TCP 服务器参数，请通过网页端配置后点击启动", "INFO")

    log_message("服务器启动完成，按 Ctrl+C 退出...")

    # 保持程序运行
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        log_message("收到 Ctrl+C，正在停止所有服务...", "WARNING")
        end_monitor_web()
        stop_http_server()
        log_message("已停止所有服务，程序退出", "SUCCESS")
        sys.exit(0)


if __name__ == "__main__":
    main()