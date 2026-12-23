from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel


@dataclass
class AgentCapabilities:
    streaming: bool = False


@dataclass
class AgentSkill:
    id: str
    name: str
    description: str
    tags: list[str] = field(default_factory=list)


@dataclass
class HTTPAuthSecurityScheme:
    scheme: str
    bearer_format: str | None = None
    description: str | None = None


@dataclass
class SecurityScheme:
    root: Any


@dataclass
class AgentCard:
    name: str
    description: str
    url: str
    version: str
    capabilities: AgentCapabilities
    default_input_modes: list[str]
    default_output_modes: list[str]
    skills: list[AgentSkill]
    security_schemes: dict[str, SecurityScheme]
    security: list[list[str]]


class JSONRPCError(BaseModel):
    message: str
    code: int = -32000

    @classmethod
    def model_validate(
        cls: type["JSONRPCError"], obj: Any, *args: Any, **kwargs: Any
    ) -> "JSONRPCError":
        if isinstance(obj, dict):
            # For errors, we typically get the error object directly in a JSON-RPC response
            # but some callers might wrap it.
            params = obj.get("params", obj) if "params" in obj else obj
            if isinstance(params, dict):
                return cls(**params)
        raise ValueError(f"Expected dict, got {type(obj)}")


class JSONParseError(JSONRPCError):
    pass


class InvalidParamsError(JSONRPCError):
    pass


class InvalidRequestError(JSONRPCError):
    pass


class MethodNotFoundError(JSONRPCError):
    pass


class TaskNotFoundError(JSONRPCError):
    pass


class TaskNotCancelableError(JSONRPCError):
    pass


class UnsupportedOperationError(JSONRPCError):
    pass


class InternalError(JSONRPCError):
    pass


class JSONRPCErrorResponse(BaseModel):
    id: Any
    error: JSONRPCError


class JSONRPCSuccessResponse(BaseModel):
    id: Any
    result: Any


@dataclass
class Part:
    root: Any


@dataclass
class TextPart:
    text: str


class Role:
    agent = "agent"
    user = "user"


@dataclass
class Message:
    message_id: str
    role: str
    parts: list[Part]
    context_id: str | None = None
    task_id: str | None = None
    metadata: dict[str, Any] | None = None


@dataclass
class TaskState:
    state: str
    timestamp: str
    message: Message


@dataclass
class TaskStatus:
    state: TaskState


@dataclass
class Task:
    id: str
    context_id: str
    status: TaskStatus
    history: list[Message] | None = None
    artifacts: list[Any] | None = None
    metadata: dict[str, Any] | None = None


@dataclass
class SendMessageRequest:
    id: Any
    method: str = "message/send"
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def model_validate(
        cls: type["SendMessageRequest"], obj: Any, *args: Any, **kwargs: Any
    ) -> "SendMessageRequest":
        if isinstance(obj, dict):
            # Handle full JSON-RPC envelope by extracting params
            params = obj.get("params", obj)
            if isinstance(params, dict):
                # We only want to pass the fields that match the dataclass
                # to avoid "unexpected keyword argument" errors.
                # a la: cls(**{k: v for k, v in params.items() if k in cls.__dataclass_fields__})
                # But for simplicity in a shim, we just extract the expected keys.
                return cls(
                    id=obj.get("id"),
                    method=obj.get("method", "message/send"),
                    params=obj.get("params", params),
                )
        raise ValueError(f"Expected dict, got {type(obj)}")


@dataclass
class SendStreamingMessageRequest:
    id: Any
    method: str = "message/stream"
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def model_validate(
        cls: type["SendStreamingMessageRequest"], obj: Any, *args: Any, **kwargs: Any
    ) -> "SendStreamingMessageRequest":
        if isinstance(obj, dict):
            params = obj.get("params", obj)
            if isinstance(params, dict):
                return cls(
                    id=obj.get("id"),
                    method=obj.get("method", "message/stream"),
                    params=obj.get("params", params),
                )
        raise ValueError(f"Expected dict, got {type(obj)}")


@dataclass
class GetTaskRequest:
    id: Any
    method: str = "tasks/get"
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def model_validate(
        cls: type["GetTaskRequest"], obj: Any, *args: Any, **kwargs: Any
    ) -> "GetTaskRequest":
        if isinstance(obj, dict):
            params = obj.get("params", obj)
            if isinstance(params, dict):
                return cls(
                    id=obj.get("id"),
                    method=obj.get("method", "tasks/get"),
                    params=obj.get("params", params),
                )
        raise ValueError(f"Expected dict, got {type(obj)}")


@dataclass
class CancelTaskRequest:
    id: Any
    method: str = "tasks/cancel"
    params: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def model_validate(
        cls: type["CancelTaskRequest"], obj: Any, *args: Any, **kwargs: Any
    ) -> "CancelTaskRequest":
        if isinstance(obj, dict):
            params = obj.get("params", obj)
            if isinstance(params, dict):
                return cls(
                    id=obj.get("id"),
                    method=obj.get("method", "tasks/cancel"),
                    params=obj.get("params", params),
                )
        raise ValueError(f"Expected dict, got {type(obj)}")


@dataclass
class MessageSendParams:
    text: str
    metadata: dict[str, Any] | None = None


@dataclass
class TaskIdParams:
    id: str


@dataclass
class TaskQueryParams:
    id: str
    historyLength: int = 10


@dataclass
class Artifact:
    artifact_id: str
    name: str
    parts: list[Part]
