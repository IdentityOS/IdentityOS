"""The evidence footer cites the concrete capability effect, not model prose."""

from core.identity import create_identity
from runtime.orchestrator import IdentityRuntime, InteractionRequest


class WriteAdapter:
    model = "footer-fixture"

    def __init__(self, path):
        self.path = str(path)

    def generate(self, context, user_input, identity, **kwargs):
        execute = kwargs["execute_tool"]
        result = execute("file_tools__write_file", {"path": self.path, "content": "year,rows\n"})
        # A model can claim anything; the footer must show what actually happened.
        return "The report was written successfully.\n" + result


def test_footer_shows_written_path_even_when_model_claims_success(tmp_path):
    runtime = IdentityRuntime(adapter=WriteAdapter(tmp_path / "completed-report.csv"))
    runtime.register(create_identity(name="Footer", identity_id="footer"))
    runtime.capability_registry.install("footer", "file_tools", config={"allowed_roots": [str(tmp_path)]})
    runtime.capability_registry.grant("footer", "file_tools", "filesystem:write")
    try:
        response = runtime.process(InteractionRequest(identity_id="footer", user_input="Write the report."))
    finally:
        runtime.shutdown()

    assert "The report was written successfully." in response.output
    assert "`file_tools.write_file`" in response.output
    assert "path=" in response.output and "completed-report.csv" in response.output
    assert (tmp_path / "completed-report.csv").read_text() == "year,rows\n"
