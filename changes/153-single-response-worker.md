# Single response Worker mode

LLM Workers can opt into `single_response` through fleet configuration. The mode
makes at most one application-level provider request per invocation, disables
retries, rejects native tool configuration and tool responses, requires exactly
one provider choice, and accepts only one valid direct `/exec` action. Default
Workers retain their existing request and response behavior.

This is an adapter-level bound. It does not guarantee one network transmission
or one provider-side execution.
