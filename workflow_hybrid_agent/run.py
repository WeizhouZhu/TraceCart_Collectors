"""启动独立的感知与执行拓扑；凭据沿用公共环境配置。"""
from tracecart_common.agent_entrypoint import main_for


def main() -> int:
    return main_for("ai.workflow_hybrid")


if __name__ == "__main__":
    raise SystemExit(main())
