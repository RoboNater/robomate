from dataclasses import dataclass, field
from typing import Any, Optional, List, Dict, Union
from pydantic import BaseModel, Field

@dataclass
class AgentCapabilities:
    streaming: bool = False

@dataclass
class AgentSkill:
    id: str
    name: str
    description: str
    tags: List[str] = field(default_factory=list)

@dataclass
class HTTPAuthSecurityScheme:
    scheme: str
    bearer_format: Optional[str] = None
    description: Optional[str] = None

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
    default_input_modes: List[str]
    default_output_modes: List[str]
    skills: List[AgentSkill]
    security_schemes: Dict[str, SecurityScheme]
    security: List[List[str]]

class JSONRPCError(BaseModel):
    message: str
    code: int = -32000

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
    parts: List[Part]
    context_id: Optional[str] = None
    task_id: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None

@dataclass
class TaskState:
    state: str
    timestamp: str
    message: Message

@dataclass
class Task:
    id: str
    context_id: str
    status: TaskState
    history: Optional[List[Message]] = None
    artifacts: Optional[List[Any]] = None
    metadata: Optional[Dict[str, Any]] = None

@dataclass
class SendMessageRequest:
    id: Any
    method: str = "message/send"
    params: Dict[str, Any] = field(default_factory=dict)

@dataclass
class SendStreamingMessageRequest:
    id: Any
    method: str = "message/stream"
    params: Dict[str, Any] = field(default_factory=dict)

@dataclass
class GetTaskRequest:
    id: Any
    method: str = "tasks/get"
    params: Dict[str, Any] = field(default_factory=dict)

@dataclass
class CancelTaskRequest:
    id: Any
    method: str = "tasks/cancel"
    params: Dict[str, Any] = field(default_factory=dict)

@dataclass
class MessageSendParams:
    text: str
    metadata: Optional[Dict[str, Any]] = None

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
    parts: List[Part]

