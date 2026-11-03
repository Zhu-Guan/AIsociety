"""Agent：把一个角色与其 LLM 客户端绑定，并产出决策。"""
from .llm import Decision, LLMFactory


class Agent:
    def __init__(self, factory: LLMFactory) -> None:
        self.factory = factory

    async def decide(self, character, observation: dict, tools: list) -> Decision:
        client = self.factory.get(character)
        return await client.decide(character, observation, tools)
