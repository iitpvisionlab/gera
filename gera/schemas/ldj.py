# encoding: utf-8
from __future__ import annotations
from typing import Any, Iterator, Iterable, TypedDict, Literal, Callable
from types import CodeType
import os
from . import GeraSchema
from ..report_window import CustomTableView
from PyQt5 import QtCore, QtWidgets, QtSql, QtGui
from ..dbutils import create_table_statement, batch, SEP
import json
import string
from collections import ChainMap

Qt = QtCore.Qt


Type = type[int | float | str]


def dict_to_keys(
    d: dict[str, Any], up: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], Type]]:
    for key, value in d.items():
        tuple_key = up + (key,)
        if isinstance(value, dict):
            yield from dict_to_keys(value, tuple_key)
        else:
            yield tuple_key, type(value)


class GeraActionBase(TypedDict):
    # first action is always activated on doubleclick
    name: str


class GeraCopyAction(GeraActionBase):
    """
    Context menu action that will allow copying custom text,
    useful for rerunning experiments in debugger
    """

    action: Literal["copy"]
    text: str


class GeraExecuteAction(GeraActionBase):
    """
    Context menu action that will execute args. First one will be available on
    double click
    """

    action: Literal["execute"]
    args: list[str]


class GeraSQL(TypedDict):
    """
    Add rows to statistics table. After each statement a 'WHERE' clause will
    be added.
    """

    action: Literal["sql"]
    statements: list[str]


class GeraRule(TypedDict):
    op: Literal["==", "<", "<=", ">=", ">", "!="]
    value: float
    bg: str  # not required
    font: str  # not required


class GeraFormattingInfo(TypedDict):
    format: str  # not required
    align: Literal["left", "right", "center"]  # not required
    rules: list[GeraRule]
    bg: str  # not required
    fg: str  # not required
    font: str  # not required


class GeraFormatting(TypedDict):
    """
    Add rows to statistics table. After each statement a 'WHERE' clause will
    be added.
    """

    action: Literal["formatting"]
    column: dict[str, GeraFormattingInfo]


GeraActions = list[
    GeraCopyAction | GeraExecuteAction | GeraSQL | GeraFormatting
]


class FormatDelegate(QtWidgets.QStyledItemDelegate):
    def __init__(
        self,
        parent: QtCore.QObject,
        align: int,
        format: str | None,
        code: CodeType | None,
        locals: dict[str, Any] | None,
    ):
        super().__init__(parent)
        self._align = align
        self._format = format
        self._code = code
        self._locals = locals

    @staticmethod
    def _rules_to_code(gfi: GeraFormattingInfo):
        QColor = QtGui.QColor
        names = iter(range(10000))

        values: dict[str, tuple[str, Any]] = {}  # a: nm, QColor(...)
        conditions: list[str] = []

        def put_val(val: str | None, f: Callable[[str], Any]) -> str:
            if val:
                if val not in values:
                    name = f"v{next(names):x}"
                    values[val] = (name, f(val))
                else:
                    name = values[val][0]
            else:
                name = "None"
            return name

        for rule in gfi.get("rules", ()):
            assert rule["op"] in ("==", "<", "<=", ">=", ">", "!=")
            var_bg = put_val(rule.get("bg"), QColor)
            var_fg = put_val(rule.get("fg"), QColor)
            if (font := rule.get("font")) and font not in values:
                raise NotImplementedError(f"font `{font}`")
            condition = (
                f"if value {rule['op']} {rule['value']}:"
                f" bg={var_bg}; fg={var_fg}\n"
            )
            conditions.append(f"el{condition}" if conditions else condition)

        var_bg = put_val(gfi.get("bg"), QColor)
        var_fg = put_val(gfi.get("fg"), QColor)
        conditions.append(
            f"{'else:' if conditions else ''}bg={var_bg}; fg={var_fg}\n"
        )

        locals = {name: value for name, value in values.values()}
        code = compile("".join(conditions), filename="ldj.py", mode="exec")
        return code, locals

    @classmethod
    def from_info(cls, parent: QtCore.QObject, gfi: GeraFormattingInfo):
        match gfi.get("align"):
            case "center":
                align = Qt.AlignmentFlag.AlignCenter
            case "right":
                align = Qt.AlignmentFlag.AlignRight
            case _:
                align = Qt.AlignmentFlag.AlignLeft
        align |= Qt.AlignmentFlag.AlignVCenter

        code, locals = cls._rules_to_code(gfi)

        return cls(parent, align, gfi.get("format"), code, locals)

    def initStyleOption(self, option: QtWidgets.QStyleOptionViewItem, index):
        super().initStyleOption(option, index)
        option.displayAlignment = self._align
        value = index.data(Qt.ItemDataRole.EditRole)
        if self._format:
            try:
                option.text = self._format % value
            except TypeError:  # likely got Null, or any non float value
                pass

        if self._code:
            try:
                exec(self._code, locals=self._locals, globals={"value": value})
            except TypeError:  # likely got Null, or any non float value
                pass
            if (bg := self._locals.pop("bg", None)) is not None:
                option.backgroundBrush = bg
            if (fg := self._locals.pop("fg", None)) is not None:
                option.palette.setColor(QtGui.QPalette.ColorRole.Text, fg)


class LDJSchema(GeraSchema):
    _gera_info: GeraActions | None

    def open(self, main_window: QtWidgets.QWidget, settings: QtCore.QSettings):
        key = self.__class__.__name__ + "_last_opened_path"
        last_opened_path = settings.value(key, "")
        file_name, _ = QtWidgets.QFileDialog.getOpenFileName(
            main_window,
            "Open LDJ Report",
            last_opened_path,
            "LDJ Report (*.ldj);;All files (*.*)",
        )
        if file_name:
            settings.setValue(key, file_name)
            return self.open_filename(file_name)

    def open_filename(self, path: str):
        from ..report_window import ReportWindow

        report_window = ReportWindow(
            path,
            lambda db: self._report_to_db(db, path),
            self.on_view_ready,
            db_statistics=self._db_statistics,
        )
        return report_window

    def _db_statistics(
        self, db: QtSql.QSqlDatabase, filter: str
    ) -> dict[str, str]:
        for command in self._gera_info or ():
            if command["action"] == "sql":
                statements = command["statements"]
                break
        else:
            return {}
        ret: dict[str, str] = {}
        filter_sql = f" WHERE {filter}" if filter else " "

        for statement in statements:
            statement += filter_sql
            q = db.exec_(statement)
            while q.next():
                record = q.record()
                ret.update(
                    {
                        record.fieldName(idx): q.value(idx)
                        for idx in range(record.count())
                    }
                )
            else:
                error = q.lastError()
                if error.isValid():
                    print(f"sql error `{error.text()}` in `{statement}`")
        return ret

    def _gera_info_to_actions(self, info: GeraActions, view: CustomTableView):
        actions: list[QtWidgets.QAction] = []
        formatting: dict[str, FormatDelegate] | None = None
        for command in info:
            match command["action"]:
                case "copy":
                    text = command["text"]
                    triggered = lambda *_, text=text: self._on_copy_action(
                        view, text
                    )
                    actions.append(
                        QtWidgets.QAction(
                            f"Copy {command['name']}",
                            view,
                            triggered=triggered,
                        )
                    )
                case "execute":
                    args = command["args"]
                    triggered = lambda *_, args=args: self._on_execute_action(
                        view, args
                    )
                    actions.append(
                        QtWidgets.QAction(
                            f"Execute {command['name']}",
                            view,
                            triggered=triggered,
                        )
                    )
                case "sql":
                    pass
                case "formatting":
                    formatting = self._process_formatting(view, command)
            if command is info[0]:
                view.activated.connect(triggered)
        return actions, formatting

    def _process_formatting(
        self, parent: QtCore.QObject, command: GeraFormatting
    ):
        return {
            col: FormatDelegate.from_info(parent, x)
            for col, x in command["column"].items()
        }

    def _cur_row_as_dict(self, view: CustomTableView) -> None | dict[str, Any]:
        model = view.model()
        index = view.currentIndex()
        if not index.isValid():
            return
        row = index.row()
        return {
            model.headerData(col_idx, Qt.Horizontal): model.index(
                row, col_idx
            ).data()
            for col_idx in range(model.columnCount())
        }

    def _on_copy_action(self, view: CustomTableView, text: str) -> None:
        data = self._cur_row_as_dict(view)
        if data is not None:
            vformat = string.Formatter().vformat
            QtWidgets.QApplication.clipboard().setText(
                vformat(text, None, ChainMap(data, os.environ))
            )

    def _on_execute_action(
        self, view: CustomTableView, args: list[str]
    ) -> None:
        data = self._cur_row_as_dict(view)
        if data is not None:
            vformat = string.Formatter().vformat
            args = [
                vformat(arg, None, ChainMap(data, os.environ)) for arg in args
            ]
            print("executing", " ".join(args))
            process = QtCore.QProcess()
            process.setProgram(args[0])
            process.setArguments(args[1:])
            if not process.startDetached():
                QtWidgets.QMessageBox.warning(
                    view, "gera", f"failed to run\n{args}"
                )

    def _iter_report(
        self, report: Iterable[dict[str, Any]], rows: list[tuple[str, ...]]
    ) -> Iterator[list[Any]]:
        supported_types = float | int | str | type(None)  # None must be NULL
        for data in report:
            ret: list[Any] = []
            for row in rows:
                value = data
                for key in row:
                    value = value.get(key)
                if not isinstance(value, supported_types):
                    value = repr(value)
                ret.append(value)
            yield ret

    @staticmethod
    def get_columns_and_types(lines: Iterable[dict[str, Any]]):
        all_keys: set[tuple[str, ...]] = set()
        all_types: dict[tuple[str, ...], set[Type]] = {}

        for datum in lines:
            for key, type in dict_to_keys(datum):
                all_keys.add(key)
                if key in all_types:
                    all_types[key].add(type)
                else:
                    all_types[key] = {type}

        all_keys_sorted = sorted(all_keys)

        def best_type(types: set[Type]) -> Type:
            if float in types:
                return float
            if int in types:
                return int
            return str

        best_types = [best_type(all_types[key]) for key in all_keys_sorted]
        all_keys_str = [SEP.join(path) for path in all_keys_sorted]
        return all_keys_sorted, all_keys_str, best_types

    def _report_to_db(self, db: QtSql.QSqlDatabase, report_filename: str):
        data: list[dict[str, Any]] = []
        with open(report_filename, "rb") as f:
            for line in f:
                data.append(json.loads(line))
        if data and "_gera_" in data[0]:
            self._gera_info = data[0].pop("_gera_")
        else:
            self._gera_info = None

        all_keys, all_keys_str, best_types = self.get_columns_and_types(data)

        row = dict(zip(all_keys_str, best_types))
        statement = create_table_statement(row, column_order=all_keys_str)
        QtSql.QSqlQuery(statement, db)
        assert db.tables() == ["report"], db.tables()

        q = QtSql.QSqlQuery(db)
        sql = "INSERT INTO report VALUES ({})".format(
            ",".join("?" * len(all_keys_str))
        )
        q.prepare(sql)

        for seq in batch(self._iter_report(data, all_keys)):
            values: list[list[Any]] = [[] for _ in all_keys_str]
            for entry in seq:
                for val, l in zip(entry, values):
                    l.append(val)

            for pos, value in enumerate(values):
                q.bindValue(pos, value)
            if not q.execBatch():
                print("execBatch:", q.lastError().text())

        q = QtSql.QSqlQuery("SELECT COUNT(*) CNT FROM report", db)
        q.first()
        print("inserted", q.value(0))
        return all_keys_str

    def on_view_ready(self, view: CustomTableView):
        if self._gera_info:
            actions, formatting = self._gera_info_to_actions(
                self._gera_info, view
            )
            view.addActions(actions)

            if formatting:
                model = view.model()
                col_idx = {
                    model.headerData(c, Qt.Orientation.Horizontal): c
                    for c in range(model.columnCount())
                }
                for col_name, delegate in formatting.items():
                    view.setItemDelegateForColumn(col_idx[col_name], delegate)
