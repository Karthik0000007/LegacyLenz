"""Every rule the converter can report, with its severity and an explanation in both languages.

blocker  The statement has no trustworthy conversion. It is never executed and never passes.
warning  The conversion runs, but behaviour can differ. A reviewer has to look at it.
info     A change without an effect on behaviour, recorded so that nothing disappears silently.
"""

from dataclasses import dataclass
from typing import Literal

Severity = Literal["blocker", "warning", "info"]


@dataclass(frozen=True)
class Rule:
    severity: Severity
    en: str
    ja: str


@dataclass(frozen=True)
class Finding:
    rule: str
    # The column, function or option concerned. Never source text beyond a name.
    detail: str = ""

    @property
    def severity(self) -> Severity:
        return RULES[self.rule].severity


RULES: dict[str, Rule] = {
    # Not converted
    "PARSER_UNSUPPORTED": Rule(
        "blocker",
        "The statement could not be parsed completely.",
        "文を完全に解析できませんでした。",
    ),
    "STATEMENT_UNSUPPORTED": Rule(
        "blocker",
        "This kind of statement is not converted automatically.",
        "この種類の文は自動変換の対象外です。",
    ),
    "TARGET_REJECTED": Rule(
        "blocker",
        "The PostgreSQL parser rejects the converted statement.",
        "変換後の文をPostgreSQLの構文解析器が受け付けません。",
    ),
    "TARGET_NOT_ALLOWED": Rule(
        "blocker",
        "The converted statement uses a feature that is not allowed here.",
        "変換後の文が、許可されていない機能を使用しています。",
    ),
    "FUNCTION_UNSUPPORTED": Rule(
        "blocker",
        "There is no verified PostgreSQL equivalent for this function.",
        "この関数には、検証済みのPostgreSQLの代替がありません。",
    ),
    "TYPE_UNSUPPORTED": Rule(
        "blocker",
        "There is no direct PostgreSQL equivalent for this data type.",
        "このデータ型に直接対応するPostgreSQLの型がありません。",
    ),
    "OPTION_UNSUPPORTED": Rule(
        "blocker",
        "This option or keyword has no equivalent in PostgreSQL.",
        "このオプションまたはキーワードに対応するPostgreSQLの機能がありません。",
    ),
    "FULLTEXT_UNSUPPORTED": Rule(
        "blocker",
        "Full-text and spatial indexes need a new design in PostgreSQL.",
        "全文検索・空間インデックスは、PostgreSQL向けの再設計が必要です。",
    ),
    "VARIABLE_UNSUPPORTED": Rule(
        "blocker",
        "User and session variables do not exist in PostgreSQL SQL.",
        "ユーザー変数・セッション変数はPostgreSQLのSQLにありません。",
    ),
    "PLACEHOLDER": Rule(
        "blocker",
        "The statement has a placeholder, so it cannot be tested on its own.",
        "プレースホルダーを含むため、単独では検証できません。",
    ),
    "ZERO_DATE": Rule(
        "blocker",
        "PostgreSQL has no date 0000-00-00. Decide which value replaces it.",
        "PostgreSQLには0000-00-00という日付がありません。代わりの値を決める必要があります。",
    ),
    "UPSERT_KEY_UNKNOWN": Rule(
        "blocker",
        "ON CONFLICT needs the unique key, but the table definition was not found.",
        "ON CONFLICTには一意キーが必要ですが、テーブル定義が見つかりません。",
    ),
    "UPSERT_KEY_AMBIGUOUS": Rule(
        "blocker",
        "MySQL reacts to every unique key, but ON CONFLICT handles exactly one.",
        "MySQLはすべての一意キーに反応しますが、ON CONFLICTが扱えるのは1つだけです。",
    ),
    "LIMITED_WRITE": Rule(
        "blocker",
        "PostgreSQL has no ORDER BY or LIMIT for UPDATE and DELETE.",
        "PostgreSQLのUPDATE・DELETEでは、ORDER BYとLIMITを使用できません。",
    ),
    "OUTER_JOIN_WRITE": Rule(
        "blocker",
        "An UPDATE or DELETE with an outer join has to be rewritten by hand.",
        "外部結合を使うUPDATE・DELETEは、手作業での書き換えが必要です。",
    ),
    "WRITE_TARGET_UNCLEAR": Rule(
        "blocker",
        "It is not clear which single table this statement changes.",
        "変更対象のテーブルを1つに特定できません。",
    ),
    "LOOSE_GROUP_BY": Rule(
        "blocker",
        "A selected column is neither grouped nor aggregated. MySQL returns an arbitrary value.",
        "GROUP BYにも集計関数にも含まれない列があります。MySQLは任意の値を返します。",
    ),
    "DISTINCT_ORDER": Rule(
        "blocker",
        "PostgreSQL cannot order a DISTINCT aggregate by another expression.",
        "DISTINCT付きの集計関数は、別の式で並べ替えることができません。",
    ),
    "IDENTIFIER_TOO_LONG": Rule(
        "blocker",
        "PostgreSQL would cut this name after 63 bytes.",
        "この名前は63バイトを超えるため、PostgreSQLでは切り詰められます。",
    ),
    # Converted, but behaviour can differ
    "GROUP_BY_UNCHECKED": Rule(
        "warning",
        "A selected column is not grouped. This only works when the primary key is grouped.",
        "GROUP BYに含まれない列があります。主キーでグループ化している場合だけ動作します。",
    ),
    "CASE_SENSITIVITY": Rule(
        "warning",
        "MySQL usually ignores upper and lower case in comparisons. PostgreSQL does not.",
        "文字列比較で、MySQLは通常大文字と小文字を区別しませんが、PostgreSQLは区別します。",
    ),
    "TEXT_ORDER": Rule(
        "warning",
        "The sort order of text depends on the collation, which differs between the databases.",
        "文字列の並び順は照合順序に依存し、両データベースで異なります。",
    ),
    "ENUM_ORDER": Rule(
        "warning",
        "MySQL sorts an ENUM by its position. The converted column sorts by its text.",
        "MySQLのENUMは定義順で並びますが、変換後の列は文字列順で並びます。",
    ),
    "REGULAR_EXPRESSION": Rule(
        "warning",
        "Regular expressions differ in syntax and in how they treat upper and lower case.",
        "正規表現は、構文と大文字・小文字の扱いが異なります。",
    ),
    "PIPES_AS_OR": Rule(
        "warning",
        "|| means OR in MySQL by default. With PIPES_AS_CONCAT it would join text.",
        "MySQLの||は既定でORを意味します。PIPES_AS_CONCATの設定時は文字列連結です。",
    ),
    "DIVISION_SCALE": Rule(
        "warning",
        "The division gives the same value but can show a different number of decimals.",
        "除算の値は同じですが、小数点以下の桁数が異なる場合があります。",
    ),
    "UNSIGNED_BIGINT": Rule(
        "warning",
        "Values above 9223372036854775807 do not fit. They fail instead of being changed.",
        "9223372036854775807を超える値は格納できず、エラーになります。",
    ),
    "UNSIGNED_CAST": Rule(
        "warning",
        "MySQL turns negative numbers into large positive ones here. PostgreSQL keeps them.",
        "MySQLは負の数を大きな正の数に変換しますが、PostgreSQLは負の数のまま扱います。",
    ),
    "INSERT_IGNORE": Rule(
        "warning",
        "INSERT IGNORE also hides other errors. The conversion only skips duplicate keys.",
        "INSERT IGNOREは他のエラーも無視しますが、変換後は重複キーだけを無視します。",
    ),
    "ASSIGNMENT_ORDER": Rule(
        "warning",
        "MySQL uses the new value of a column that was set earlier in the same UPDATE.",
        "MySQLでは、同じUPDATEで先に代入した列は新しい値で評価されます。",
    ),
    "IDENTITY_VALUE": Rule(
        "warning",
        "Rows with explicit ids do not move the sequence. Reset it after loading the data.",
        "IDを明示した挿入ではシーケンスが進みません。データ投入後に再設定してください。",
    ),
    "LAST_INSERT_ID": Rule(
        "warning",
        "LASTVAL() returns the last value of any sequence. RETURNING is the safer choice.",
        "LASTVAL()は直前に使われた任意のシーケンスの値を返します。RETURNINGの方が安全です。",
    ),
    "TIME_ZONE": Rule(
        "warning",
        "The result depends on the time zone of the session.",
        "結果はセッションのタイムゾーンに依存します。",
    ),
    "TIME_RANGE": Rule(
        "warning",
        "MySQL TIME can hold durations up to 838 hours. PostgreSQL TIME is a time of day.",
        "MySQLのTIMEは最大838時間を保持できますが、PostgreSQLのTIMEは時刻のみです。",
    ),
    "DATE_PARSING": Rule(
        "warning",
        "MySQL returns NULL for an invalid date. PostgreSQL reports an error.",
        "不正な日付に対し、MySQLはNULLを返し、PostgreSQLはエラーになります。",
    ),
    "NULL_IN_GREATEST": Rule(
        "warning",
        "MySQL returns NULL when one value is NULL. PostgreSQL ignores NULL values.",
        "値の1つがNULLの場合、MySQLはNULLを返し、PostgreSQLはNULLを無視します。",
    ),
    "HEX_LITERAL": Rule(
        "warning",
        "The hexadecimal literal is converted to bytes, not to a number.",
        "16進リテラルは数値ではなくバイト列に変換されます。",
    ),
    "GROUP_CONCAT_ORDER": Rule(
        "warning",
        "The values are joined as text, so numbers are sorted as text too.",
        "値を文字列として連結するため、数値も文字列順で並びます。",
    ),
    "ZEROFILL": Rule(
        "warning",
        "Leading zeros were part of the display format and are lost.",
        "表示用の先頭のゼロ埋めは失われます。",
    ),
    "INDEX_PREFIX": Rule(
        "warning",
        "The index covers the whole column instead of its first characters.",
        "インデックスは先頭の文字だけでなく、列全体が対象になります。",
    ),
    "UNIQUE_PREFIX": Rule(
        "blocker",
        "The key makes only the first characters unique. That rule needs its own design.",
        "先頭の文字だけに一意制約があります。この規則は個別の設計が必要です。",
    ),
    "INLINE_REFERENCE": Rule(
        "warning",
        "MySQL before version 9 ignores this inline foreign key, so it is left out.",
        "バージョン9より前のMySQLはこの列内の外部キーを無視するため、変換していません。",
    ),
    "CHARSET_CONVERSION": Rule(
        "warning",
        "The data uses another character set and must be converted to UTF-8 when it is loaded.",
        "別の文字コードのデータです。移行時にUTF-8への変換が必要です。",
    ),
    "SCHEMA_QUALIFIER": Rule(
        "warning",
        "A MySQL database name becomes a PostgreSQL schema, which must exist.",
        "MySQLのデータベース名はPostgreSQLのスキーマになります。事前に作成が必要です。",
    ),
    "RESULT_NAME_CASE": Rule(
        "warning",
        "The result column is returned in lower case. Check code that reads it by name.",
        "結果の列名は小文字で返されます。列名で参照するコードを確認してください。",
    ),
    "SESSION_SETTING": Rule(
        "warning",
        "This session setting is removed. Check whether the script depends on it.",
        "このセッション設定は削除されます。スクリプトが依存していないか確認してください。",
    ),
    "FOREIGN_KEYS_OFF": Rule(
        "warning",
        "With FOREIGN_KEY_CHECKS=0 MySQL does not check or cascade here. PostgreSQL does.",
        "FOREIGN_KEY_CHECKS=0の間、MySQLは外部キーの検査や連鎖処理を行いませんが、PostgreSQLは行います。",
    ),
    # Changes without an effect on behaviour
    "SESSION_STATEMENT": Rule(
        "info",
        "The statement only controls the MySQL client or session and is removed.",
        "MySQLのクライアントやセッションを制御する文のため、削除しました。",
    ),
    "STORAGE_OPTION": Rule(
        "info",
        "The storage option exists only in MySQL and is removed.",
        "MySQL固有の格納オプションのため、削除しました。",
    ),
    "INDEX_HINT": Rule("info", "The index hint is removed.", "インデックスヒントを削除しました。"),
    "COLUMN_POSITION": Rule(
        "info",
        "PostgreSQL always adds a column at the end.",
        "PostgreSQLでは、列は常に末尾に追加されます。",
    ),
    "TYPE_CHANGED": Rule(
        "info",
        "The data type is replaced by one with at least the same range.",
        "同等以上の範囲を持つデータ型に置き換えました。",
    ),
    "UNSIGNED_CHECK": Rule(
        "info",
        "UNSIGNED becomes a wider type with a check for values of zero or more.",
        "UNSIGNEDは、より広い型と0以上のCHECK制約に変換しました。",
    ),
    "ENUM_CHECK": Rule(
        "info",
        "The ENUM becomes text with a check for the allowed values.",
        "ENUMは、許可する値のCHECK制約を持つ文字列型に変換しました。",
    ),
    "AUTO_INCREMENT": Rule(
        "info",
        "AUTO_INCREMENT becomes an identity column.",
        "AUTO_INCREMENTはIDENTITY列に変換しました。",
    ),
    "ON_UPDATE_TRIGGER": Rule(
        "info",
        "ON UPDATE CURRENT_TIMESTAMP becomes a trigger.",
        "ON UPDATE CURRENT_TIMESTAMPはトリガーに変換しました。",
    ),
    "INDEX_SEPARATE": Rule(
        "info",
        "The index becomes a separate CREATE INDEX statement.",
        "インデックスは独立したCREATE INDEX文に変換しました。",
    ),
    "INDEX_RENAMED": Rule(
        "info",
        "Index names must be unique in the whole schema, so the table name is added.",
        "インデックス名はスキーマ全体で一意である必要があるため、テーブル名を付加しました。",
    ),
    "FOREIGN_KEY_MOVED": Rule(
        "info",
        "The foreign key is added after the table that it refers to.",
        "外部キーは、参照先のテーブルを作成した後に追加します。",
    ),
    "IDENTIFIER_CASE": Rule(
        "info",
        "Names are written in lower case, as PostgreSQL does without quotes.",
        "名前は、引用符がない場合のPostgreSQLの動作に合わせて小文字にしました。",
    ),
    "VIEW_OPTION": Rule(
        "info",
        "The definer and algorithm of the view are removed. The new owner runs it.",
        "ビューのDEFINERとALGORITHMは削除しました。新しい所有者の権限で実行されます。",
    ),
    "GENERATED_STORED": Rule(
        "info",
        "PostgreSQL 16 stores generated columns instead of computing them on read.",
        "PostgreSQL 16の生成列は、読み取り時の計算ではなく保存されます。",
    ),
}
