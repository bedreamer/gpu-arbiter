"""GPU Arbiter —— 单卡显存互斥控制中台。

四个类别（llm / image / video / audio）排队互斥，任意时刻只有一个持有 GPU：
llm 走 Strata，其余走 ComfyUI；跨后端切换卸载对方进程，同后端换类只释放显存。
"""

__version__ = "1.6.0"
__all__ = ["__version__"]
