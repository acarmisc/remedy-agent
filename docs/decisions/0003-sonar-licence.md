# Sonar's licence and AI tools

This is not legal advice.

The Sonar analyzers ship under the [Sonar Source-Available License](https://www.sonarsource.com/license/ssal/).
It grants rights for a "Non-competitive Purpose", which excludes "employing, using, or engaging
artificial intelligence technology that is not part of the Program to ingest, interpret, analyze,
train on, or interact with the data provided by the Program". Read literally, that covers this agent,
and internal use too. Sonar also publishes an MCP server meant for AI agents and states that its
documented use is allowed.

So:

- Get written confirmation from SonarSource before regular use, in your company or at a customer.
- `sonar.source: mcp` reads issues in the documented way. Verification still reads the second scan
  through the Web API, and passes remaining issues to the model as feedback. The MCP option alone
  does not settle the question.
- We bundle no Sonar analyzer, rule text or skill. Rule descriptions are read from your server.
