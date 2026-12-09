import uuid
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any

class NodeInput(BaseModel):
    """Standardized input envelope passed to every node's execution method."""
    trace_id: str = Field(default_factory=lambda: f"trace-{uuid.uuid4().hex[:8]}")
    data: str
    config: Dict[str, Any] = Field(default_factory=dict)
    context: Dict[str, Any] = Field(default_factory=dict)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    input_schema: Optional[Dict[str, Any]] = None
    output_schema: Optional[Dict[str, Any]] = None

class NodeOutput(BaseModel):
    """Standardized output envelope returned by every node after execution."""
    trace_id: str
    #todo- need to change to accept any kind of data. e.g. binary, json, docs, pdfs etc...
    data: str
    # Canonical parsed/typed node response (dict, list, primitive, binary, or error object)
    # populated by BaseNode.run() and used by the workflow engine to replace final_response.
    response: Any = None
    status: str = "success"  # "success" or "failure"
    error_message: Optional[str] = None
    error_code: int = 200  # Default to 2000 for successful node execution, can be overridden by specific nodes
    violations: List[str] = Field(default_factory=list)
    # DESIGN CHANGE (node timing -> metadata): start_time/end_time/latency_ms are no
    # longer top-level fields. BaseNode.run stamps them (epoch + ISO-8601) into
    # metadata via app.utils.time_utils.build_timing_metadata.
    metadata: Dict[str, Any] = Field(default_factory=dict)