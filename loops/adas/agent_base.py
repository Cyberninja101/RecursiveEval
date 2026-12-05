"""LLM agent building blocks, ported from ADAS `_mgsm/search.py` (Apache-2.0). See NOTICE.md."""
from __future__ import annotations

import copy
import json
import random
import re
import string
from collections import namedtuple

import backoff
import openai

from harness.client import BudgetExhausted, Harness

Info = namedtuple('Info', ['name', 'author', 'content', 'iteration_idx'])

FORMAT_INST = lambda request_keys: f"""Reply EXACTLY with the following JSON format.\n{str(request_keys)}\nDO NOT MISS ANY REQUEST FIELDS and ensure that your response is a well-formed JSON object!\n"""  # noqa: E731
ROLE_DESC = lambda role: f"You are a {role}."  # noqa: E731

SETTINGS = {"model": None, "max_tokens": 4096, "send_temperature": False, "json_mode": False, "extra_body": {}}
_client = None


def configure(harness: Harness, model: str, max_tokens: int = 4096, send_temperature: bool = False,
              json_mode: bool = False, extra_body: dict | None = None) -> None:
    """extra_body: provider fields sent on every call, e.g. {"reasoning": {"max_tokens": 3000}} for reasoning models
    that otherwise spend the whole output cap thinking."""
    global _client
    _client = harness.openai()
    SETTINGS.update(model=model, max_tokens=max_tokens, send_temperature=send_temperature, json_mode=json_mode,
                    extra_body=dict(extra_body or {}))


def random_id(length=4):
    characters = string.ascii_letters + string.digits
    return ''.join(random.choice(characters) for _ in range(length))


def extract_json(text: str) -> dict:
    text = (text or "").strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in response")
    return json.loads(text[start:end + 1])


@backoff.on_exception(backoff.expo, (openai.RateLimitError, openai.APIConnectionError, openai.InternalServerError),
                      max_tries=6)
def _create(messages: list[dict], temperature: float | None, purpose: str):
    kw = {"model": SETTINGS["model"], "messages": messages, "max_tokens": SETTINGS["max_tokens"]}
    if SETTINGS["send_temperature"] and temperature is not None:
        kw["temperature"] = temperature
    if SETTINGS["json_mode"]:
        kw["response_format"] = {"type": "json_object"}
    try:
        return _client.chat.completions.create(**kw, extra_headers={"X-Purpose": purpose},
                                               extra_body=SETTINGS["extra_body"] or None)
    except openai.APIStatusError as e:
        if e.status_code == 402:
            raise BudgetExhausted(str(e)) from None
        raise


def get_json_response_from_gpt(msg, model, system_message, temperature=0.5, purpose="agent"):
    response = _create([{"role": "system", "content": system_message}, {"role": "user", "content": msg}],
                       temperature, purpose)
    json_dict = extract_json(response.choices[0].message.content)
    assert json_dict is not None
    return json_dict


def get_json_response_from_gpt_reflect(msg_list, model, temperature=0.8, purpose="meta"):
    response = _create(msg_list, temperature, purpose)
    json_dict = extract_json(response.choices[0].message.content)
    assert json_dict is not None
    return json_dict


class LLMAgentBase():
    """
    Attributes:
    """

    def __init__(self, output_fields: list, agent_name: str,
                 role='helpful assistant', model=None, temperature=0.5) -> None:
        self.output_fields = output_fields
        self.agent_name = agent_name

        self.role = role
        self.model = model or SETTINGS["model"]
        self.temperature = temperature

        # give each instance a unique id
        self.id = random_id()

    def generate_prompt(self, input_infos, instruction) -> str:
        # construct system prompt
        output_fields_and_description = {key: f"Your {key}." for key in self.output_fields}
        system_prompt = ROLE_DESC(self.role) + "\n\n" + FORMAT_INST(output_fields_and_description)

        # construct input infos text
        input_infos_text = ''
        for input_info in input_infos:
            if isinstance(input_info, Info):
                (field_name, author, content, iteration_idx) = input_info
            else:
                continue
            if author == self.__repr__():
                author += ' (yourself)'
            if field_name == 'task':
                input_infos_text += f'# Your Task:\n{content}\n\n'
            elif iteration_idx != -1:
                input_infos_text += f'### {field_name} #{iteration_idx + 1} by {author}:\n{content}\n\n'
            else:
                input_infos_text += f'### {field_name} by {author}:\n{content}\n\n'

        prompt = input_infos_text + instruction
        return system_prompt, prompt

    def query(self, input_infos: list, instruction, iteration_idx=-1) -> dict:
        system_prompt, prompt = self.generate_prompt(input_infos, instruction)
        try:
            response_json = {}
            response_json = get_json_response_from_gpt(prompt, self.model, system_prompt, self.temperature,
                                                       purpose=f"tuner:{self.agent_name}")
            assert len(response_json) == len(self.output_fields), "not returning enough fields"
        except (ValueError, AssertionError, KeyError, TypeError):
            # Malformed model output only. API errors (402 budget, 400 refusals) propagate: swallowing
            # them would let a loop spin forever on free failed calls.
            # try to fill in the missing field
            for key in self.output_fields:
                if key not in response_json and len(response_json) < len(self.output_fields):
                    response_json[key] = ''
            for key in copy.deepcopy(list(response_json.keys())):
                if len(response_json) > len(self.output_fields) and key not in self.output_fields:
                    del response_json[key]
        output_infos = []
        for key in self.output_fields:
            value = response_json.get(key, '')
            if not isinstance(value, str):
                value = json.dumps(value)
            output_infos.append(Info(key, self.__repr__(), value, iteration_idx))
        return output_infos

    def __repr__(self):
        return f"{self.agent_name} {self.id}"

    def __call__(self, input_infos: list, instruction, iteration_idx=-1):
        return self.query(input_infos, instruction, iteration_idx=iteration_idx)


class AgentSystem():
    def __init__(self) -> None:
        pass
