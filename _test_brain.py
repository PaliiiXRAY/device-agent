import agent_brain

print("agent_brain imports OK")
print("VOICE_MAX_SECONDS:", agent_brain.VOICE_MAX_SECONDS)
print("DEFAULT_MAX_SECONDS:", agent_brain.DEFAULT_MAX_SECONDS)
print("rescue fn callable:", callable(agent_brain._rescue_pseudo_tool_call))

test1 = '{"name": "context_now", "parameters": {}}'
print("rescue test1:", agent_brain._rescue_pseudo_tool_call(test1))

test2 = 'Sure, here is what I can do!'
print("rescue test2 (should be None):", agent_brain._rescue_pseudo_tool_call(test2))
