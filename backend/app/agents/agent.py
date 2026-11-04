"""Agent：把一个角色与其 LLM 客户端绑定，并产出决策。"""
from .llm import Decision, LLMFactory


class Agent:
    def __init__(self, factory: LLMFactory) -> None:
        self.factory = factory

    async def decide(self, character, observation: dict, tools: list) -> Decision:
        client = self.factory.get(character)
        return await client.decide(character, observation, tools)

    async def evaluate(self, character, world_context: str) -> str:
        """游戏结束时让该角色用自然语言复盘自己与（部分）他人。失败降级为占位文本。"""
        client = self.factory.get(character)
        return await client.evaluate(character, world_context)
