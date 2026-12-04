import argparse
from getpass import getpass
from pathlib import Path

from accounts import Accounts
from maintenance import backup, restore
from settings import data_dir, public_access_enabled


def main():
    parser = argparse.ArgumentParser(description="纹样工作台账户与备份管理")
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("init", help="首次启动时创建管理员")
    user = commands.add_parser("user", help="创建账户，或重设该账户的密码和角色")
    user.add_argument("username")
    user.add_argument("--role", choices=["member", "admin"], required=True)
    commands.add_parser("backup", help="保存至全新目录").add_argument("destination", type=Path)
    recovery = commands.add_parser("restore", help="校验并恢复到全新目录")
    recovery.add_argument("source", type=Path)
    recovery.add_argument("destination", type=Path)
    args = parser.parse_args()
    try:
        if args.action == "init" and public_access_enabled():
            return
        if args.action in {"init", "user"}:
            accounts = Accounts(data_dir() / "workbench.sqlite3")
            if args.action == "init":
                if accounts.has_admin():
                    return
                args.username = input("首次启动，请输入管理员用户名: ").strip()
                args.role = "admin"
            password = getpass("输入密码（至少12个字符）: ")
            if password != getpass("再次输入密码: "):
                parser.error("两次密码不一致。")
            accounts.set_user(args.username, password, args.role)
            print("账户已保存。该账户的旧会话已注销。")
        elif args.action == "backup":
            backup(data_dir(), args.destination)
            print(f"备份已保存 {args.destination.resolve()}")
        else:
            restore(args.source, args.destination)
            print(f"恢复成功。停服后设置 PATTERN_DATA_DIR={args.destination.resolve()} 并重新启动。")
    except (ValueError, OSError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()

