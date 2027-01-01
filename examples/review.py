"""Try patch review in a disposable project, without a model or credentials."""
from pathlib import Path
from tempfile import TemporaryDirectory

from app.coding import CodingSession


def preview(directory: Path) -> None:
    project = directory / "shop"
    project.mkdir()
    source = project / "pricing.py"
    source.write_bytes(b"def subtotal(price, quantity):\n    return price + quantity\n")
    session = CodingSession(project, directory / "session")
    original = session.dispatch("read_file", {"path": source.name})
    if not original["ok"]:
        raise RuntimeError(original["error"])
    change = session.dispatch("edit_file", {
        "path": source.name,
        "expected_sha256": original["sha256"],
        "old_string": "price + quantity",
        "new_string": "price * quantity",
    })
    if not change["ok"]:
        raise RuntimeError(change["error"])

    review = session.prepare_review()
    print(review["diff"])
    print("审批前的源文件", source.read_text(encoding="utf-8"), sep="\n")
    if input("将以上修改写入临时项目？[y/N] ").strip().lower() == "y":
        session.approve_and_apply(review["review_id"], approved=True)
    print("最终的源文件", source.read_text(encoding="utf-8"), sep="\n")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="taskbuddy-demo-") as directory:
        preview(Path(directory))
