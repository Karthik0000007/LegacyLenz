from legacylens.evidence.routes import link_routes
from legacylens.evidence.scan import FileScan, scan_file


def scan(files: dict[str, str]) -> list[FileScan]:
    languages = {"py": "python", "js": "javascript"}
    return link_routes(
        [
            scan_file(path, languages[path.rsplit(".", 1)[-1]], text.encode())
            for path, text in files.items()
        ]
    )


def routes(scans: list[FileScan]) -> list[str]:
    return sorted(f.name for s in scans for f in s.facts if f.kind == "route")


ORDERS = """from fastapi import APIRouter
router = APIRouter(prefix="/orders")
@router.get("/{id}")
def show(id): ...
"""


def test_prefix_from_another_file_completes_the_path() -> None:
    main = """from fastapi import FastAPI, APIRouter
from shop.orders import router as orders_router
def create():
    app = FastAPI()
    api = APIRouter(prefix="/api")
    api.include_router(orders_router, prefix="/v1")
    app.include_router(api)
"""
    scans = scan({"main.py": main, "shop/orders.py": ORDERS})
    assert routes(scans) == ["GET /api/v1/orders/{id}"]
    (route,) = [f for s in scans for f in s.facts if f.kind == "route"]
    assert (route.attributes["mount_path"], route.attributes["mount_line"]) == ("main.py", 6)


def test_computed_prefix_is_reported_instead_of_documented() -> None:
    main = """from fastapi import FastAPI
from shop import orders
app = FastAPI()
app.include_router(orders.router, prefix=settings.prefix)
"""
    scans = scan({"main.py": main, "shop/orders.py": ORDERS})
    assert routes(scans) == []
    assert (scans[1].status, scans[1].issues[0].code) == ("partial", "ROUTE_NOT_LITERAL")


def test_mount_of_an_unknown_router_is_reported() -> None:
    main = "from fastapi import FastAPI\nfrom lib import r\napp = FastAPI()\n"
    scans = scan({"main.py": main + 'app.include_router(r, prefix="/x")\n'})
    assert [i.code for i in scans[0].issues] == ["ROUTER_NOT_FOUND"]


def test_express_router_mounted_by_module() -> None:
    app = """const express = require("express");
const orders = require("./routes/orders");
const app = express();
app.use("/orders", orders);
"""
    router = """const router = require("express").Router();
const express = require("express");
const r = express.Router();
r.get("/:id", (req, res) => res.end());
module.exports = r;
"""
    assert routes(scan({"app.js": app, "routes/orders.js": router})) == ["GET /orders/:id"]
