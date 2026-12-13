"""baostock 网络自检：判断“登录失败：网络接收错误”到底是网络、端口还是服务端限流"""
import socket
import time

HOST = "www.baostock.com"
PORT = 10030


def check_dns():
    try:
        socket.gethostbyname(HOST)
        print(f"[1] DNS 解析 {HOST} ……… 正常")
        return True
    except Exception as e:
        print(f"[1] DNS 解析失败：{e}（网络不通或域名被拦截）")
        return False


def check_tcp():
    try:
        s = socket.create_connection((HOST, PORT), timeout=8)
        s.close()
        print(f"[2] TCP 连接 {HOST}:{PORT} ……… 正常")
        return True
    except Exception as e:
        print(f"[2] TCP 连接 {HOST}:{PORT} 失败：{e}")
        print("    说明 10030 端口被防火墙/杀毒软件/公司网络拦住，或当前网络出不去")
        return False


def check_login():
    try:
        import baostock as bs
    except ImportError:
        print("[3] 未安装 baostock，先 pip install baostock")
        return
    for i in range(3):
        lg = bs.login()
        print(f"[3] 第 {i+1} 次登录：error_code={lg.error_code} msg={lg.error_msg}")
        if lg.error_code == "0":
            rs = bs.query_history_k_data_plus(
                "sh.600000", "date,close", start_date="2026-11-20",
                end_date="2026-11-27", frequency="d", adjustflag="3")
            rows = []
            while rs.error_code == "0" and rs.next():
                rows.append(rs.get_row_data())
            print(f"    取数测试：拿到 {len(rows)} 条K线，登录完全正常")
            bs.logout()
            return
        try:
            bs.logout()
        except Exception:
            pass
        time.sleep(10)
    print("\n结论：三次登录都失败。若 [1][2] 正常，多为服务端临时限流，"
          "等 10~30 分钟再试；若 [2] 失败，是本地网络/防火墙拦了 10030 端口。")


if __name__ == "__main__":
    check_dns()
    check_tcp()
    check_login()
