"""Enable an isolated checkout without creating or changing a global installation."""
from pathlib import Path


def main():
    root = Path(__file__).resolve().parents[1]
    if not (root / "pyproject.toml").is_file() or not (root / "aggregate_search/config.py").is_file():
        raise SystemExit("请从项目源码目录运行开发初始化。")
    directory = root / ".aggregate-search"
    marker = root / ".aggregate-search-dev"
    if directory.resolve() != directory or directory.resolve() == (Path.home() / ".aggregate-search").resolve():
        raise SystemExit("开发配置目录必须独立，不能链接到其它位置。")
    directory.mkdir(exist_ok=True, mode=0o700)
    if not marker.exists():
        with marker.open("x", encoding="utf8") as stream:
            stream.write("Isolated checkout. See docs/development.md.\n")
    if marker.is_symlink() or not marker.is_file():
        raise SystemExit("开发标记无效。")
    print(f"开发配置目录：{directory}，启动开发环境中的 aggregate-search init 即可生成模板。")


if __name__ == "__main__":
    main()
