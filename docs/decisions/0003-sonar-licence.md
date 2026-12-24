# Sonar's licence and AI tools

This is not legal advice.

The Sonar analyzers ship under the Sonar Source-Available License. It restricts using external AI
tools to interpret data that the program provides. Sonar also publishes an MCP server meant for AI
agents and states that its documented use is allowed.

So:

- Get written confirmation from SonarSource before using this agent at a customer.
- `sonar.source: mcp` reads issues in the documented way. Verification still reads the second scan
  through the Web API, and passes remaining issues to the model as feedback. The MCP option alone
  does not settle the question.
- We bundle no Sonar analyzer, rule text or skill. Rule descriptions are read from your server.
