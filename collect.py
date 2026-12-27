"""Read Instagram Insights, archive weekly data and build the static dashboard."""
import argparse
import base64
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, time as clock, timedelta
from pathlib import Path
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
ZONE = ZoneInfo("America/Sao_Paulo")
DAY = timedelta(days=1)
WEEK = 7 * DAY
CHECK_START = date(2026, 12, 8)
# Conta de anúncios AutoZone Ads (ID público, não é segredo). Fixa
# como padrão porque a descoberta me/... é recusada para token de
# usuário do sistema; META_AD_ACCOUNT_ID continua como override
# ("auto" força a descoberta automática).
DEFAULT_AD_ACCOUNT_ID = "383957012015995"
METRICS = {
    "views": "views",
    "reach": "reach",
    "total_interactions": "interactions",
    "comments": "comments",
    "profile_links_taps": "profile_button_taps",
    # viewers: alcance deduplicado recomendado pela Meta como mais
    # preciso que reach; gravado como evidência, sem breakdown.
    "viewers": "viewers",
}


# Observações independentes realizadas no Meta Business Suite em 23/12/2026.
# Usadas apenas para recuperar lacunas históricas da API (viewers W01-W04,
# colaborações/feed pré-backfill e stories_total expirados). Interações
# permanecem 100% na Graph API nas 3 visões (o MBS soma shares duas vezes).
MBS_VERIFIED_2026_12_23 = {
    "2026-08-30": {"end": "2026-09-05", "interactions_mbs": 7325, "feed": 9, "feed_owned": 6, "collaborations": 3, "collab_post": 0, "collab_reel": 3, "viewers": 533187},
    "2026-09-06": {"end": "2026-09-12", "interactions_mbs": 6352, "feed": 5, "feed_owned": 4, "collaborations": 1, "collab_post": 0, "collab_reel": 1, "viewers": 518180},
    "2026-09-13": {"end": "2026-09-19", "interactions_mbs": 12823, "feed": 9, "feed_owned": 5, "collaborations": 4, "collab_post": 0, "collab_reel": 4, "viewers": 513036},
    "2026-09-20": {"end": "2026-09-26", "interactions_mbs": 15457, "feed": 13, "feed_owned": 5, "collaborations": 8, "collab_post": 0, "collab_reel": 8, "viewers": 552166},
    "2026-09-27": {"end": "2026-10-03", "interactions_mbs": 9253, "feed": 8, "feed_owned": 5, "collaborations": 3, "collab_post": 0, "collab_reel": 3},
    "2026-10-04": {"end": "2026-10-10", "interactions_mbs": 5336, "feed": 7, "feed_owned": 6, "collaborations": 1, "collab_post": 0, "collab_reel": 1},
    "2026-10-11": {"end": "2026-10-17", "interactions_mbs": 6323, "feed": 5, "feed_owned": 4, "collaborations": 1, "collab_post": 0, "collab_reel": 1},
    "2026-10-18": {"end": "2026-10-24", "interactions_mbs": 7325, "feed": 12, "feed_owned": 6, "collaborations": 6, "collab_post": 0, "collab_reel": 6},
    "2026-10-25": {"end": "2026-10-31", "interactions_mbs": 6614, "feed": 10, "feed_owned": 4, "collaborations": 6, "collab_post": 0, "collab_reel": 6},
    "2026-11-01": {"end": "2026-11-07", "interactions_mbs": 4853, "feed": 5, "feed_owned": 4, "collaborations": 1, "collab_post": 0, "collab_reel": 1},
    "2026-11-08": {"end": "2026-11-14", "interactions_mbs": 8892, "feed": 10, "feed_owned": 6, "collaborations": 4, "collab_post": 0, "collab_reel": 4},
    "2026-11-15": {"end": "2026-11-21", "interactions_mbs": 6707, "feed": 6, "feed_owned": 4, "collaborations": 2, "collab_post": 0, "collab_reel": 2},
    "2026-11-22": {"end": "2026-11-28", "interactions_mbs": 22493, "feed": 9, "feed_owned": 6, "collaborations": 3, "collab_post": 1, "collab_reel": 2},
    "2026-11-29": {"end": "2026-12-05", "interactions_mbs": 9236, "feed": 7, "feed_owned": 7, "collaborations": 0, "collab_post": 0, "collab_reel": 0},
    "2026-12-06": {"end": "2026-12-12", "interactions_mbs": 3415, "feed": 5, "feed_owned": 4, "collaborations": 1, "collab_post": 0, "collab_reel": 1},
    "2026-12-13": {"end": "2026-12-19", "interactions_mbs": 7104, "feed": 10, "feed_owned": 7, "collaborations": 3, "collab_post": 0, "collab_reel": 3, "stories_total": 27},
    "2026-12-20": {"end": "2026-12-22", "interactions_mbs": 2177, "feed": 3, "feed_owned": 3, "collaborations": 0, "collab_post": 0, "collab_reel": 0, "stories_total": 12},
}
INTERACTION_COMPONENTS = ("likes", "comments", "shares", "saves", "replies", "reposts")


class GraphError(Exception):
    def __init__(self, status, code=None, subcode=None, message=None):
        super().__init__(f"HTTP {status}, código Meta {code or 'indisponível'}")
        self.status = status
        self.code = code
        self.subcode = subcode
        self.message = (message or "")[:300] or None


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class Graph:
    def __init__(self, token, version):
        self.token = token
        self.version = version
        self.opener = build_opener(NoRedirect())
        self.missing = set()

    def get(self, path, **params):
        url = f"https://graph.facebook.com/{self.version}/{path}"
        if params:
            url += "?" + urlencode(params)

        request = Request(
            url,
            headers={"Authorization": f"Bearer {self.token}"},
        )

        for attempt in range(3):
            try:
                with self.opener.open(request, timeout=25) as response:
                    payload = json.load(response)

                if "error" in payload:
                    err = payload["error"]
                    raise GraphError(400, err.get("code"), err.get("error_subcode"), err.get("message"))

                return payload

            except HTTPError as error:
                try:
                    err = json.load(error).get("error", {})
                    code = err.get("code")
                    subcode = err.get("error_subcode")
                    message = err.get("message")
                except (ValueError, OSError):
                    code = subcode = message = None

                if attempt == 2 or (
                    error.code not in {429, 500, 502, 503, 504}
                    and code not in {4, 17, 32, 613, 80002}
                ):
                    raise GraphError(error.code, code, subcode, message) from None

            except (URLError, TimeoutError):
                if attempt == 2:
                    raise RuntimeError(
                        "Falha de conexão com a API da Meta."
                    ) from None

            time.sleep(2 ** attempt)

    def pages(self, path, **params):
        cursors = set()

        while True:
            payload = self.get(path, **params)
            yield payload["data"]

            paging = payload.get("paging", {})
            if not paging.get("next"):
                return

            after = paging.get("cursors", {}).get("after")
            if not after or after in cursors:
                raise RuntimeError("A Meta retornou uma paginação incompleta.")

            cursors.add(after)
            params["after"] = after

    def insights(self, node, names, *, context, **params):
        try:
            return self.get(
                f"{node}/insights",
                metric=",".join(names),
                **params,
            )["data"]

        except GraphError as error:
            if error.code not in {10, 100, 200, 3006}:
                raise

            if len(names) == 1:
                self.missing.add((context, names[0], error.code))
                return []

        return [
            item
            for name in names
            for item in self.insights(
                node,
                [name],
                context=context,
                **params,
            )
        ]


def integer(value):
    return value if type(value) is int else None


def insights_total(item, media=False):
    value = integer(item.get("total_value", {}).get("value"))

    if value is None and media and len(item.get("values", [])) == 1:
        value = integer(item["values"][0].get("value"))

    return value


def breakdown(item):
    result = {}

    for group in item.get("total_value", {}).get("breakdowns", []):
        for entry in group.get("results", []):
            values = entry.get("dimension_values", [])
            value = integer(entry.get("value"))

            if len(values) == 1 and value is not None:
                result[values[0]] = value

    return result


def midnight(day):
    return datetime.combine(day, clock.min, ZONE)


def reconciled_split(metrics, probes):
    """Media-product breakdown is a proxy, never a verified organic attribution."""
    split = {"organic": {}, "paid": {}, "residual": {}}
    for raw, key in (("views", "views"), ("reach", "reach"),
                     ("total_interactions", "interactions"), ("comments", "comments")):
        buckets = probes.get(raw, {})
        if not buckets:
            continue
        if "AD" in buckets:
            split["paid"][key] = buckets["AD"]
        organic = [v for k, v in buckets.items() if k != "AD"]
        if organic:
            split["organic"][key] = sum(organic)
            if key == "reach":
                split.setdefault("organic_sources", {})["reach"] = "media_product_type_non_ad"
        if key in split["organic"] and key in split["paid"] and key in metrics:
            difference = split["organic"][key] + split["paid"][key] - metrics[key]
            if key == "reach":
                split["overlap_reach"] = difference
            else:
                split["residual"][key] = -difference
    apply_engagement(metrics, split)
    return split


def reconcile_ads_metrics(split, metrics):
    """Derive organic new_followers from account total minus paid_follows.

    Content metrics (views, reach, interactions, comments) stay on the
    Instagram Insights media_product_type breakdown so all content KPIs
    share a single API and definition.
    """
    total, paid = metrics.get("new_followers"), split["paid"].get("new_followers")
    if isinstance(total, int) and isinstance(paid, int) and total >= paid:
        split["organic"]["new_followers"] = total - paid
    else:
        split["organic"].pop("new_followers", None)
    apply_engagement(metrics, split)


def apply_engagement(metrics, split):
    """Use the same account follower base for all traffic origins."""
    base = metrics.get("followers") or metrics.get("engagement_base")
    for part in (metrics, split["organic"], split["paid"]):
        part.pop("engagement", None)
        if isinstance(base, int) and base > 0 and isinstance(part.get("interactions"), int):
            part["engagement"] = part["interactions"] / base * 100


def attach_ads(split, ads, legacy=None):
    """Attach Ads Insights attribution strictly for followers and ad link clicks.

    - new_followers: total account instagram_profile_follow (without
      publisher_platform breakdown), because every Instagram profile follow
      belongs to the Instagram account regardless of which Meta placement
      served the ad. Falls back to legacy unsegmented capture when available.
    - ad_link_clicks: scoped strictly to publisher_platform == "instagram".
    """
    sources = split.setdefault("paid_sources", {})
    if ads.get("status") == "ok" and ads.get("scope") == "instagram":
        split["ads_scope"] = "instagram"
        clicks = ads.get("paid_link_clicks")
        if isinstance(clicks, int) and clicks >= 0:
            split["paid"]["ad_link_clicks"] = clicks
            sources["ad_link_clicks"] = "paid_link_clicks"
        for src_key, dst_key in (
            ("paid_active_ads", "active_ads"),
            ("paid_active_campaigns", "active_campaigns"),
            ("paid_boosted_posts", "boosted_posts"),
        ):
            val = ads.get(src_key)
            if isinstance(val, int) and val >= 0:
                split["paid"][dst_key] = val
                sources[dst_key] = src_key

    account_follows = ads.get("paid_follows_account")
    if not isinstance(account_follows, int) and ads.get("follows_scope") == "account_instagram_profile":
        account_follows = ads.get("paid_follows")
    if not isinstance(account_follows, int) and isinstance(legacy, dict) and legacy.get("status") == "ok":
        account_follows = legacy.get("paid_follows")

    if isinstance(account_follows, int) and account_follows >= 0:
        split["paid"]["new_followers"] = account_follows
        sources["new_followers"] = "paid_follows_account"
    elif ads.get("status") == "ok" and ads.get("scope") == "instagram":
        ig_follows = ads.get("paid_follows")
        if isinstance(ig_follows, int) and ig_follows >= 0:
            split["paid"]["new_followers"] = ig_follows
            sources["new_followers"] = "paid_follows"


def check_reconciliation():
    sample = reconciled_split(
        {"views": 100, "reach": 80, "interactions": 50, "comments": 10, "new_followers": 20},
        {
            "views": {"POST": 60, "AD": 30},
            "reach": {"POST": 70, "AD": 20},
            "total_interactions": {"POST": 35, "AD": 15},
            "comments": {"POST": 7, "AD": 3},
        },
    )
    assert sample["residual"]["views"] == 10
    assert sample["overlap_reach"] == 10
    assert sample["paid"]["reach"] == 20
    assert sample["organic"]["interactions"] == 35
    attach_ads(
        sample,
        {"status": "ok", "scope": "instagram", "paid_reach": 99, "paid_interactions": 99, "paid_follows": 5, "paid_follows_account": 8, "paid_link_clicks": 12},
    )
    reconcile_ads_metrics(sample, {"new_followers": 20})
    assert sample["paid"]["reach"] == 20
    assert sample["paid"]["interactions"] == 15
    assert sample["paid"]["new_followers"] == 8
    assert sample["organic"]["new_followers"] == 12
    assert sample["paid"]["ad_link_clicks"] == 12
    missing = reconciled_split({"views": 30}, {"views": {"POST": 30}})
    assert "views" not in missing["paid"]
    attach_ads(missing, {"status": "ok", "paid_follows": 5, "paid_link_clicks": 10})
    assert "ad_link_clicks" not in missing["paid"]
    assert "new_followers" not in missing["paid"]
    attach_ads(missing, {"status": "ok", "scope": "instagram", "paid_follows": 5}, {"status": "ok", "paid_follows": 7})
    assert missing["paid"]["new_followers"] == 7
    assert "new_followers" not in missing["organic"]


def account_metrics(graph, account, start, stop):
    params = {
        "period": "day",
        "metric_type": "total_value",
        "since": int(midnight(start).timestamp()),
        "until": int(midnight(stop).timestamp()) - 1,
    }

    metrics = {}
    probes = {}

    for item in graph.insights(
        account,
        list(METRICS),
        context="conta",
        **params,
    ):
        name = item["name"]

        if name in METRICS:
            value = insights_total(item)
            if value is not None:
                metrics[METRICS[name]] = value

    try:
        components = graph.insights(account, list(INTERACTION_COMPONENTS), context="componentes de interação", **params)
        probes["interaction_components"] = {
            item["name"]: value for item in components
            if (value := insights_total(item)) is not None
        }
    except (GraphError, RuntimeError):
        probes["interaction_components_status"] = "unavailable"
    # Não substituir total_interactions pela soma sem validar a definição.

    # Probes de evidência: além do recorte por formato, reach/views por
    # seguidor/não-seguidor. É o que distingue, numa semana fora da
    # curva (ex.: alcance de story WK16), audiência nova de não
    # seguidores (cara de anúncio/placement) de audiência da base.
    # Nota: views usa "follower_type", reach usa "follow_type".
    for metric, dimension, probe_key in [
        ("follows_and_unfollows", "follow_type", "follows_and_unfollows"),
        ("views", "media_product_type", "views"),
        ("reach", "media_product_type", "reach"),
        ("total_interactions", "media_product_type", "total_interactions"),
        ("comments", "media_product_type", "comments"),
        ("profile_links_taps", "contact_button_type", "profile_links_taps"),
        ("reach", "follow_type", "reach_by_follow_type"),
        ("views", "follower_type", "views_by_follower_type"),
    ]:
        items = graph.insights(
            account,
            [metric],
            context="detalhamento",
            breakdown=dimension,
            **params,
        )

        if items:
            probes[probe_key] = breakdown(items[0])

    follows = probes.get("follows_and_unfollows", {})
    follow_key = os.getenv("META_NEW_FOLLOWERS_BUCKET")

    if follow_key in follows:
        metrics["new_followers"] = follows[follow_key]
    elif "FOLLOWER" in follows:
        metrics["new_followers"] = follows["FOLLOWER"]
    elif "FOLLOW" in follows:
        metrics["new_followers"] = follows["FOLLOW"]

    for lost_key in ("NON_FOLLOWER", "UNFOLLOW", "UNFOLLOWER"):
        if lost_key in follows:
            metrics["lost_followers"] = follows[lost_key]
            break
    if "new_followers" in metrics and "lost_followers" in metrics:
        metrics["net_followers"] = (
            metrics["new_followers"] - metrics["lost_followers"]
        )

    # Cliques no link do site x botões de contato são métricas
    # diferentes e não se substituem:
    # - profile_links_taps (total em profile_button_taps, breakdown
    #   contact_button_type em probes) conta só botões de contato do
    #   perfil: endereço, ligar, e-mail, texto, reservar. NÃO inclui
    #   o link da bio/site. Total 0 com breakdown vazio nas 16
    #   semanas é consistente com nenhum toque nesses botões (ou
    #   botões não configurados), não com falta de permissão: a
    #   mesma chamada retorna as demais métricas e a Meta devolve
    #   conjunto vazio, não erro, quando não há dado.
    # - website_clicks é a métrica de toques no link do site do
    #   perfil. A Meta retirou a série temporal dela em 08/01/2025
    #   e ela saiu da tabela atual da API, sem substituta de conta;
    #   o total_value segue respondendo nesta conta, mas pode parar
    #   sem aviso. Por isso a fonte fica gravada e rotulada.
    items = graph.insights(
        account,
        ["website_clicks"],
        context="link do perfil",
        **params,
    )

    if items:
        value = insights_total(items[0])
        if value is not None:
            metrics["profile_clicks"] = value
            metrics["profile_clicks_source"] = "website_clicks"
            probes["website_clicks"] = {"total": value}

    buckets = probes.get("views", {})

    if (
        buckets
        and not ({"REEL", "REELS"} <= set(buckets))
        and not (
            "FEED" in buckets
            and {"POST", "CAROUSEL_CONTAINER"} & set(buckets)
        )
        and sum(buckets.values()) == metrics.get("views")
    ):
        metrics["organic_views"] = sum(
            value
            for key, value in buckets.items()
            if key != "AD"
        )

    split = reconciled_split(metrics, probes)
    story_views = probes.get("views", {}).get("STORY")
    if story_views is not None:
        metrics["story_views"] = story_views
    story_reach = probes.get("reach", {}).get("STORY")
    if story_reach is not None:
        metrics["story_reach"] = story_reach

    # Separação orgânico/pago de seguidores: a API de conta do
    # Instagram NÃO quebra follows_and_unfollows por origem (só
    # follow_type FOLLOWER/NON_FOLLOWER) nem website_clicks por
    # origem. A rota real é o Ads Insights: instagram_profile_follow
    # é o follow atribuído aos anúncios (janela de atribuição da
    # conta de anúncios). Com ele, orgânico = total - pago atribuído
    # (derivado, rotulado). Exige conta de anúncios + ads_read no
    # token; sem isso, grava o motivo e não fabrica split.
    probes["ads_attribution"] = ads_attribution(graph, start, stop)
    attach_ads(split, probes["ads_attribution"])
    reconcile_ads_metrics(split, metrics)

    return metrics, probes, split


def ads_attribution(graph, start, stop):
    """Follows e cliques de link atribuídos aos anúncios na semana.

    Conta de anúncios: META_AD_ACCOUNT_ID se definida; senão a
    AutoZone Ads fixa (DEFAULT_AD_ACCOUNT_ID), direto em
    act_<id>/insights, sem descoberta me/... (recusada para token
    de usuário do sistema). META_AD_ACCOUNT_ID="auto" força a
    descoberta: se o token enxerga exatamente uma conta ativa, usa
    essa; com várias, não escolhe sozinho.
    """
    cached = getattr(graph, "_ads_attribution_account", None)
    if cached is not None:
        ad_account = cached
    else:
        ad_account = os.getenv(
            "META_AD_ACCOUNT_ID", DEFAULT_AD_ACCOUNT_ID
        ).strip()
        if ad_account.lower() == "auto":
            ad_account = ""
    if ad_account and not ad_account.startswith("act_"):
        ad_account = "act_" + ad_account
    if cached == "":
        return {"status": "sem_conta_unica"}
    stage = "adaccounts"
    try:
        if not ad_account:
            # Token de usuário do sistema não aceita me/adaccounts
            # ("Unsupported get request", código 100). Tenta as
            # rotas de ativos atribuídos e de negócios antes de
            # desistir da descoberta automática.
            rows_acc = []
            discovery_errors = []
            for path in (
                "me/adaccounts",
                "me/assigned_ad_accounts",
            ):
                try:
                    payload = graph.get(
                        path,
                        fields="id,name,account_status",
                        limit=50,
                    )
                    rows_acc = payload.get("data", [])
                    break
                except GraphError as error:
                    discovery_errors.append(
                        {"path": path, "code": error.code}
                    )
            if not rows_acc:
                try:
                    businesses = graph.get(
                        "me/businesses", fields="id", limit=50
                    ).get("data", [])
                except GraphError as error:
                    businesses = []
                    discovery_errors.append(
                        {"path": "me/businesses", "code": error.code}
                    )
                seen = set()
                for business in businesses:
                    for edge in (
                        "owned_ad_accounts",
                        "client_ad_accounts",
                    ):
                        try:
                            found = graph.get(
                                f"{business['id']}/{edge}",
                                fields="id,name,account_status",
                                limit=50,
                            ).get("data", [])
                        except GraphError as error:
                            discovery_errors.append(
                                {
                                    "path": f"business/{edge}",
                                    "code": error.code,
                                }
                            )
                            continue
                        for row in found:
                            if row.get("id") not in seen:
                                seen.add(row.get("id"))
                                rows_acc.append(row)
            if not rows_acc and discovery_errors:
                graph._ads_attribution_account = ""
                return {
                    "status": "indisponivel",
                    "code": discovery_errors[-1]["code"],
                    "stage": stage,
                    "discovery_errors": discovery_errors,
                }
            active = [
                row["id"]
                for row in rows_acc
                if row.get("account_status") == 1
            ]
            if len(active) != 1:
                graph._ads_attribution_account = ""
                return {
                    "status": "sem_conta_unica",
                    "active_ad_accounts": len(active),
                    "ad_accounts": [
                        {"id": r.get("id"), "name": r.get("name"), "account_status": r.get("account_status")}
                        for r in rows_acc
                    ],
                }
            ad_account = active[0]
        graph._ads_attribution_account = ad_account
        stage = "insights"
        time_range = json.dumps(
            {
                "since": start.isoformat(),
                "until": (stop - DAY).isoformat(),
            }
        )
        # instagram_profile_follow é campo do Ads Insights (follows
        # do perfil atribuídos aos anúncios, desde jul/2025); sem
        # pedir o campo ele não volta, e ele não aparece como
        # action_type em actions nesta conta. Tenta do pedido
        # completo ao mínimo, para um campo recusado não derrubar
        # a leitura inteira.
        attempts = [
            {"fields": "impressions,reach,inline_link_clicks,actions,instagram_profile_follow", "level": "account", "time_range": time_range},
            {"fields": "impressions,reach,inline_link_clicks,actions", "level": "account", "time_range": time_range},
            {"fields": "inline_link_clicks,actions,instagram_profile_follow", "level": "account", "time_range": time_range},
            {"fields": "instagram_profile_follow,actions", "level": "account", "time_range": time_range},
            {"fields": "inline_link_clicks,actions", "level": "account", "time_range": time_range},
            {"fields": "actions", "level": "account", "time_range": time_range},
            {"fields": "actions", "time_range": time_range},
        ]
        payload = None
        last_error = None
        for params in attempts:
            try:
                payload = graph.get(f"{ad_account}/insights", breakdowns="publisher_platform", **params)
                break
            except GraphError as error:
                last_error = error
        if payload is None:
            raise last_error
    except GraphError as error:
        return {
            "status": "indisponivel",
            "code": error.code,
            "subcode": getattr(error, "subcode", None),
            "message": getattr(error, "message", None),
            "stage": stage,
        }
    rows = payload.get("data", [])
    if not rows:
        return {"status": "sem_dados", "ad_account": ad_account}
    matched = [row for row in rows if row.get("publisher_platform") == "instagram"]
    if len(matched) != 1:
        return {"status": "sem_dados_instagram", "ad_account": ad_account}
    row = matched[0]
    result = {"status": "ok", "ad_account": ad_account, "scope": "instagram"}
    def ad_number(value):
        try:
            n = float(value)
            return int(n) if math.isfinite(n) and n >= 0 else None
        except (TypeError, ValueError):
            return None

    for field, target in (("impressions", "paid_impressions"), ("reach", "paid_reach")):
        value = ad_number(row.get(field))
        if value is not None and value >= 0:
            result[target] = value
    if "actions" in row:
        action_values = {
            action.get("action_type"): ad_number(action.get("value"))
            for action in (row.get("actions") or [])
        }
        # Gross post interactions avoids the broader post_engagement
        # count, which includes clicks and video views.
        gross = action_values.get("post_interaction_gross")
        if gross is not None and gross >= 0:
            result["paid_interactions"] = gross
        comment = action_values.get("comment")
        if comment is not None and comment >= 0:
            result["paid_comments"] = comment
        elif "comment" not in action_values:
            result["paid_comments"] = 0
    follows = row.get("instagram_profile_follow")
    if follows is not None:
        try:
            result["paid_follows_instagram"] = int(float(follows))
        except (TypeError, ValueError):
            pass
    clicks = row.get("inline_link_clicks")
    if clicks is not None:
        try:
            result["paid_link_clicks"] = int(float(clicks))
        except (TypeError, ValueError):
            pass
    result["action_types"] = sorted(
        {
            str(action.get("action_type"))
            for action in row.get("actions", []) or []
            if action.get("action_type")
        }
    )
    for action in row.get("actions", []) or []:
        if action.get("action_type") in (
            "instagram_profile_follow",
            "onsite_conversion.ig_profile_follow",
        ):
            if "paid_follows_instagram" not in result:
                try:
                    result["paid_follows_instagram"] = int(
                        float(action.get("value", 0))
                    )
                except (TypeError, ValueError):
                    pass
        if action.get("action_type") == "link_click":
            try:
                result["paid_link_clicks_actions"] = int(
                    float(action.get("value", 0))
                )
            except (TypeError, ValueError):
                pass

    # instagram_profile_follow sem breakdown de publisher_platform:
    # todo seguidor ganho no perfil do Instagram pertence ao Instagram,
    # mesmo quando o anúncio foi exibido em outro placement (Facebook/Threads).
    account_follows = None
    for follow_params in (
        {"fields": "instagram_profile_follow,actions", "level": "account", "time_range": time_range},
        {"fields": "actions", "level": "account", "time_range": time_range},
    ):
        try:
            account_payload = graph.get(f"{ad_account}/insights", **follow_params)
            account_rows = account_payload.get("data", [])
            if account_rows:
                arow = account_rows[0]
                if arow.get("instagram_profile_follow") is not None:
                    account_follows = ad_number(arow.get("instagram_profile_follow"))
                if account_follows is None:
                    for action in arow.get("actions", []) or []:
                        if action.get("action_type") in (
                            "instagram_profile_follow",
                            "onsite_conversion.ig_profile_follow",
                        ):
                            account_follows = ad_number(action.get("value"))
                            if account_follows is not None:
                                break
            break
        except GraphError:
            continue

    if account_follows is not None:
        result["paid_follows_account"] = account_follows
        result["paid_follows"] = account_follows
        result["follows_scope"] = "account_instagram_profile"
    elif "paid_follows_instagram" in result:
        result["paid_follows"] = result["paid_follows_instagram"]
        result["follows_scope"] = "instagram"

    # Contexto de campanha no mesmo recorte Instagram e intervalo dos KPIs.
    # A lista é ordenada por investimento. Ausência de permissão fica explícita.
    try:
        campaigns = []
        for page in graph.pages(
            f"{ad_account}/insights",
            fields="campaign_id,campaign_name,spend,impressions,inline_link_clicks",
            level="campaign",
            breakdowns="publisher_platform",
            time_range=time_range,
            limit=100,
        ):
            for item in page:
                if item.get("publisher_platform") != "instagram":
                    continue
                try:
                    spend = float(item["spend"])
                    if not math.isfinite(spend) or spend < 0:
                        continue
                except (KeyError, ValueError, TypeError):
                    continue
                campaigns.append({
                    "id": str(item.get("campaign_id", "")),
                    "name": item.get("campaign_name") or "Campanha sem nome",
                    "spend": round(spend, 2),
                    "impressions": ad_number(item.get("impressions")),
                    "clicks": ad_number(item.get("inline_link_clicks")),
                })
        if campaigns:
            result["campaign_context"] = {
                "status": "ok",
                "scope": "instagram",
                "total_spend": round(sum(x["spend"] for x in campaigns), 2),
                "campaigns": sorted(campaigns, key=lambda x: x["spend"], reverse=True)[:5],
                "campaign_count": len(campaigns),
            }
        else:
            result["campaign_context"] = {"status": "sem_dados"}
    except (GraphError, RuntimeError):
        result["campaign_context"] = {"status": "indisponivel"}

    # Volume exclusivo da visão Pago: anúncios e campanhas veiculados no
    # posicionamento Instagram + publicações orgânicas impulsionadas.
    try:
        ig_ad_ids = set()
        ig_campaign_ids = set()
        for page in graph.pages(
            f"{ad_account}/insights",
            fields="ad_id,campaign_id,impressions",
            level="ad",
            breakdowns="publisher_platform",
            time_range=time_range,
            limit=500,
        ):
            for ad_row in page:
                if ad_row.get("publisher_platform") != "instagram":
                    continue
                if (ad_number(ad_row.get("impressions")) or 0) <= 0:
                    continue
                if ad_row.get("ad_id"):
                    ig_ad_ids.add(str(ad_row["ad_id"]))
                if ad_row.get("campaign_id"):
                    ig_campaign_ids.add(str(ad_row["campaign_id"]))
        result["paid_active_ads"] = len(ig_ad_ids)
        result["paid_active_campaigns"] = len(ig_campaign_ids)

        if ig_ad_ids:
            boosted_media = set()
            ad_list = sorted(ig_ad_ids)
            for idx in range(0, len(ad_list), 50):
                chunk = ad_list[idx:idx + 50]
                try:
                    batch = graph.get(
                        "",
                        ids=",".join(chunk),
                        fields="creative{effective_instagram_media_id,instagram_permalink_url}",
                    )
                    for info in batch.values():
                        if not isinstance(info, dict):
                            continue
                        creative = info.get("creative") or {}
                        media_ref = creative.get("effective_instagram_media_id") or creative.get("instagram_permalink_url")
                        if media_ref:
                            boosted_media.add(str(media_ref))
                except (GraphError, RuntimeError):
                    boosted_media = None
                    break
            if boosted_media is not None:
                result["paid_boosted_posts"] = len(boosted_media)
    except (GraphError, RuntimeError):
        pass

    return result


def backfill_ads_attribution(graph, state):
    """Preenche ads_attribution das semanas históricas sem split.

    O Ads Insights tem histórico; sem isso só as 2 semanas recentes
    teriam quebra orgânico/pago de seguidores. Mescla no probe sem
    tocar nos demais dados gravados da semana.
    """
    for start_key in sorted(state.get("weeks", {})):
        probes = state.setdefault("probes", {}).setdefault(start_key, {})
        existing = probes.get("ads_attribution", {})
        if (
            existing.get("status") == "ok"
            and existing.get("scope") == "instagram"
            and existing.get("follows_scope") == "account_instagram_profile"
            and "paid_impressions" in existing and "paid_reach" in existing
            and "paid_active_ads" in existing
        ):
            continue
        start = date.fromisoformat(start_key)
        stop = date.fromisoformat(state["weeks"][start_key]["end"]) + DAY
        result = ads_attribution(graph, start, stop)
        if existing and existing.get("scope") != "instagram":
            probes.setdefault("ads_attribution_legacy", existing)
        if result.get("status") == "ok" and result.get("scope") == "instagram":
            probes["ads_attribution"] = {**(existing if existing.get("scope") == "instagram" else {}), **result}
        elif existing.get("status") != "ok":
            probes["ads_attribution"] = result
        if result.get("status") in {"sem_conta_unica", "indisponivel"}:
            # Sem conta única ou sem permissão, repetir nas outras
            # semanas só grava o mesmo erro; para aqui.
            break


_THUMB_CACHE = {}


def _resize_jpeg(data):
    """Reduz a miniatura para 200px de largura (JPEG q55).

    Tenta Pillow e depois ImageMagick (presente no ubuntu-latest do
    GitHub Actions); sem nenhum dos dois, devolve None e o chamador
    mantém a URL original.
    """
    try:
        from PIL import Image

        image = Image.open(io.BytesIO(data)).convert("RGB")
        image.thumbnail((200, 400))
        buffer = io.BytesIO()
        image.save(buffer, "JPEG", quality=55, optimize=True)
        return buffer.getvalue()
    except Exception:
        pass
    for command in ("convert", "magick"):
        binary = shutil.which(command)
        if not binary:
            continue
        try:
            result = subprocess.run(
                [binary, "-", "-resize", "200x400>", "-quality", "55", "jpg:-"],
                input=data,
                capture_output=True,
                timeout=30,
                check=True,
            )
            if result.stdout[:2] == b"\xff\xd8":
                return result.stdout
        except Exception:
            continue
    return None


def embed_thumbnail(url):
    """Baixa a miniatura do CDN e devolve um data URI JPEG reduzido.

    As URLs assinadas do CDN do Instagram expiram em ~6 dias (parâmetro
    oe); guardar só a URL fazia a imagem sumir do card na semana
    seguinte, e story expirado não tem como recuperar. Embutir a
    miniatura no archive.json/index.html (texto, sem arquivo binário)
    preserva a evidência visual sem mudar o workflow.
    """
    if not url or not url.startswith("https://"):
        return None
    if url in _THUMB_CACHE:
        return _THUMB_CACHE[url]
    embedded = None
    try:
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with build_opener().open(request, timeout=25) as response:
            data = response.read(3_000_000)
        if data[:2] == b"\xff\xd8" or data[:4] == b"\x89PNG":
            resized = _resize_jpeg(data)
            if resized:
                embedded = (
                    "data:image/jpeg;base64,"
                    + base64.b64encode(resized).decode("ascii")
                )
    except Exception:
        embedded = None
    _THUMB_CACHE[url] = embedded
    return embedded


def persist_highlight_images(state):
    """Embute miniaturas ainda em URL e marca stories expirados.

    Roda no fim de cada coleta: reaproveita data URI já gravado para o
    mesmo id, baixa o que ainda estiver válido e, para story cuja URL
    já expirou (irrecuperável), remove a URL quebrada e marca
    image_expired em vez de deixar placeholder cinza.
    """
    entries = [
        item
        for week in state.get("weeks", {}).values()
        for item in week.get("highlights", [])
    ] + list(state.get("stories", {}).values())
    known = {
        item["id"]: item["image"]
        for item in entries
        if item.get("id")
        and str(item.get("image", "")).startswith("data:image/")
    }
    for item in entries:
        image = item.get("image") or ""
        if image.startswith("data:image/"):
            item.pop("image_expired", None)
            continue
        if not image.startswith("https://"):
            continue
        embedded = known.get(item.get("id")) or embed_thumbnail(image)
        if embedded:
            item["image"] = embedded
            item.pop("image_expired", None)
            if item.get("id"):
                known[item["id"]] = embedded
        elif item.get("type") == "story":
            item.pop("image", None)
            item["image_expired"] = True


def captured_media(graph, item, story=False, collaborative=False):
    product = item.get("media_product_type")
    kind = "story" if story else "reel" if product == "REELS" else "post"
    stamp = datetime.fromisoformat(item["timestamp"]).astimezone(ZONE)
    title = " ".join((item.get("caption") or "").split())[:140]
    kind_label = {
        "post": "Post",
        "reel": "Reel",
        "story": "Story",
    }[kind]

    featured = {
        "id": item["id"],
        "type": kind,
        "date": stamp.date().isoformat(),
        "published_at": stamp.strftime("%d/%m/%Y %H:%M"),
        "published_iso": stamp.isoformat(timespec="seconds"),
        "title": title or f"{kind_label} · {stamp:%d/%m às %Hh%M}",
    }
    if collaborative:
        featured["collaborative"] = True

    image = item.get("thumbnail_url") or (item.get("media_url") if item.get("media_type") != "VIDEO" else None)
    if image:
        # URL do CDN expira em ~6 dias; embutir a miniatura já na
        # captura, principalmente story, que depois não se recupera.
        featured["image"] = embed_thumbnail(image) or image

    if not story and item.get("permalink"):
        featured["url"] = item["permalink"]

    like_count = integer(item.get("like_count"))
    if like_count is not None:
        featured["likes"] = like_count

    comments_count = integer(item.get("comments_count"))
    if comments_count is not None:
        featured["comments"] = comments_count

    field_names = {
        "views": "views",
        "reach": "reach",
        "total_interactions": "interactions",
        "likes": "likes",
        "shares": "shares",
        "saved": "saved",
        "comments": "comments",
        # follows por mídia: contas que começaram a seguir a partir
        # deste conteúdo (atribuição do conteúdo orgânico).
        "follows": "follows",
    }

    if story:
        field_names["link_clicks"] = "story_clicks"

    if collaborative:
        # Mídias colaborativas de terceiros costumam recusar /insights;
        # faz 1 chamada em lote sem expandir métrica por métrica.
        try:
            insights = graph.get(
                f"{item['id']}/insights",
                metric=",".join(field_names),
            ).get("data", [])
        except GraphError as error:
            if error.code not in {10, 100, 200, 3006}:
                raise
            insights = []
    else:
        insights = graph.insights(
            item["id"],
            list(field_names),
            context=kind,
        )

    for result in insights:
        key = field_names.get(result["name"])
        value = insights_total(result, media=True)

        if key and value is not None:
            featured[key] = value

    # Evidência de cliques no link da bio por conteúdo:
    # profile_activity com breakdown action_type inclui
    # BIO_LINK_CLICKED. Não substitui o total da conta
    # (website_clicks), mas permite conferir a ordem de grandeza
    # quando a métrica de conta parar de responder.
    if not collaborative:
        activity = graph.insights(
            item["id"],
            ["profile_activity"],
            context=kind,
            breakdown="action_type",
        )
        if activity:
            actions = breakdown(activity[0])
            if "BIO_LINK_CLICKED" in actions:
                featured["bio_link_clicks"] = actions["BIO_LINK_CLICKED"]

    return featured


# --- Temperatura de viralização: Frio / Morno / Quente ---------------------
# Score de cada conteúdo contra a mediana da própria conta no
# mesmo formato (post, reel ou story) em semanas fiscais anteriores,
# sem a própria semana na baseline. Componentes (média geométrica ponderada das razões):
#   alcance projetado em 24h  35%   visualizações projetadas em 24h  20%
#   compartilhamentos/alcance 20%   salvamentos/alcance             15%
#   comentários/alcance        5%   curtidas/alcance                 5%
# A projeção usa a curva de crescimento f(t) = (t/(t+3h))^0,7, que
# concentra boa parte do alcance nas primeiras horas: o valor observado
# na idade t é escalado por f(24h)/f(t). Componentes sem dado
# (ex.: salvamentos indisponíveis) saem e os pesos são renormalizados.
# Graus: Frio < 0,8x a mediana; Morno 0,8x-1,5x; Quente > 1,5x.
# A coleta roda de 4 em 4 horas. O grau é calculado das métricas atuais
# contra a mediana do formato (idade limitada a 24h na projeção, para
# conteúdo maduro comparar o resultado final com a mediana), então todo
# conteúdo com métricas suficientes tem grau, inclusive já publicado.
# A predição nasce do primeiro snapshot disponível nas primeiras horas
# (entre 20 minutos e cerca de 6h de idade): alcance previsto em 24h e
# 7 dias pela mesma curva, faixa de +-50% e confiança baixa explícita.
# No fechamento, previsto vs real = real / previsto x 100.
# Conteúdo sem métricas suficientes aparece como "sem leitura".
TEMP_METRICS = ("views", "reach", "likes", "comments", "shares", "saved")
TEMP_WEIGHTS = {
    "reach": 0.35,
    "views": 0.20,
    "shares_rate": 0.20,
    "saved_rate": 0.15,
    "comments_rate": 0.05,
    "likes_rate": 0.05,
}


def growth_fraction(age_hours):
    age = max(age_hours, 0.05)
    return (age / (age + 3)) ** 0.7


def project(value, age_hours, target_hours):
    if value is None:
        return None
    return value * growth_fraction(target_hours) / growth_fraction(age_hours)


def temperature_baseline(state, before=None):
    """Medianas por formato de semanas anteriores a `before`.

    A própria semana avaliada fica fora da baseline (sem contaminação)
    e não há histórico fixo sobreposto: só destaques arquivados de
    semanas fiscais anteriores.
    """
    samples = {}
    for start, week in state.get("weeks", {}).items():
        if before is not None and start >= before:
            continue
        for item in week.get("highlights", []):
            samples.setdefault(item["type"], []).append(item)

    baseline = {}
    for kind, items in samples.items():
        entry = {}
        for key in ("views", "reach"):
            values = [i[key] for i in items if i.get(key)]
            if len(values) >= 3:
                entry[key] = median(values)
        for key in ("shares", "saved", "comments", "likes"):
            rates = [
                i[key] / i["reach"]
                for i in items
                if i.get("reach") and i.get(key) is not None
            ]
            if len(rates) >= 3:
                entry[key + "_rate"] = median(rates)
        if entry:
            baseline[kind] = entry
    return baseline


def temperature_score(kind, snapshot, age_hours, baseline):
    # Sem fallback para outro formato: story sem histórico próprio
    # fica sem leitura até acumular semanas anteriores.
    base = baseline.get(kind)
    if not base:
        return None

    ratios = {}
    for key in ("reach", "views"):
        projected = project(snapshot.get(key), age_hours, 24)
        if projected is not None and base.get(key):
            ratios[key] = projected / base[key]
    reach = snapshot.get("reach")
    if reach:
        for key in ("shares", "saved", "comments", "likes"):
            rate_key = key + "_rate"
            if snapshot.get(key) is not None and base.get(rate_key):
                ratios[rate_key] = (snapshot[key] / reach) / base[rate_key]

    if not ratios:
        return None

    weight = sum(TEMP_WEIGHTS[key] for key in ratios)
    score = math.exp(
        sum(TEMP_WEIGHTS[key] * math.log(max(ratio, 0.01)) for key, ratio in ratios.items())
        / weight
    )
    return round(score, 2)


def temperature_level(score):
    if score is None:
        return None
    if score < 0.8:
        return "Frio"
    if score <= 1.5:
        return "Morno"
    return "Quente"


def record_snapshots(state, entries, now):
    """Grava snapshots e atualiza grau/predição. Retorna True se algo mudou."""
    temperature = state.setdefault("temperature", {})
    baselines = {}
    changed = False

    for entry in entries:
        media_id = entry.get("id")
        published = entry.get("published_iso")
        if not media_id or not published:
            continue
        published_at = datetime.fromisoformat(published)
        age_hours = (now - published_at).total_seconds() / 3600
        if age_hours < 0 or age_hours > 24 * 8:
            continue

        record = temperature.setdefault(
            media_id,
            {
                "type": entry["type"],
                "published_iso": published,
                "snapshots": [],
            },
        )
        snapshot = {"at": now.isoformat(timespec="seconds")}
        for key in TEMP_METRICS:
            if entry.get(key) is not None:
                snapshot[key] = entry[key]

        last = record["snapshots"][-1] if record["snapshots"] else None
        same = last and all(
            last.get(key) == snapshot.get(key) for key in TEMP_METRICS
        )
        if not same:
            record["snapshots"].append(snapshot)
            # Mantém o primeiro snapshot (base da predição) e os recentes.
            if len(record["snapshots"]) > 97:
                record["snapshots"] = (
                    record["snapshots"][:1] + record["snapshots"][-96:]
                )
            changed = True
        else:
            snapshot = last

        # Predição: primeiro snapshot das primeiras horas (até ~6h,
        # compatível com a coleta de 4 em 4 horas).
        if "prediction" not in record:
            for snap in record["snapshots"]:
                snap_age = (
                    datetime.fromisoformat(snap["at"]) - published_at
                ).total_seconds() / 3600
                if 20 / 60 <= snap_age <= 6 and snap.get("reach"):
                    reach_24 = project(snap["reach"], snap_age, 24)
                    reach_7d = project(snap["reach"], snap_age, 24 * 7)
                    record["prediction"] = {
                        "based_on_age_min": round(snap_age * 60),
                        "reach_24h": round(reach_24),
                        "reach_24h_range": [
                            round(reach_24 * 0.5),
                            round(reach_24 * 1.5),
                        ],
                        "reach_7d": round(reach_7d),
                        "reach_7d_range": [
                            round(reach_7d * 0.5),
                            round(reach_7d * 1.5),
                        ],
                        "confidence": "baixa",
                    }
                    changed = True
                    break

        # Fechamento previsto vs real em 24h e 7 dias.
        prediction = record.get("prediction")
        if prediction:
            for label, hours in (("24h", 24), ("7d", 24 * 7)):
                key = "closure_" + label
                if key in record or age_hours < hours:
                    continue
                actual = next(
                    (
                        snap.get("reach")
                        for snap in record["snapshots"]
                        if (
                            datetime.fromisoformat(snap["at"]) - published_at
                        ).total_seconds()
                        / 3600
                        >= hours
                    ),
                    None,
                )
                if actual and prediction.get("reach_" + label):
                    record[key] = {
                        "actual_reach": actual,
                        "predicted_reach": prediction["reach_" + label],
                        "pct_of_prediction": round(
                            actual / prediction["reach_" + label] * 100
                        ),
                    }
                    changed = True

        # Leitura inicial: snapshot nas primeiras ~6h (coleta de 4h).
        early = any(
            (
                datetime.fromisoformat(snap["at"]) - published_at
            ).total_seconds()
            / 3600
            <= 6
            for snap in record["snapshots"]
        )
        # Grau das métricas atuais, com ou sem leitura inicial: idade
        # limitada a 24h para conteúdo maduro comparar o final com a
        # mediana. Métricas iguais às do último snapshot: mantém o
        # grau, sem commit.
        published_day = published_at.date()
        week_start = (
            published_day - (published_day.weekday() + 1) % 7 * DAY
        ).isoformat()
        if week_start not in baselines:
            baselines[week_start] = temperature_baseline(
                state, before=week_start
            )
        score = temperature_score(
            entry["type"],
            snapshot,
            min(age_hours, 24),
            baselines[week_start],
        )
        new_state = {
            "early": early,
            "score": score,
            "level": temperature_level(score),
        }
        if any(record.get(key) != value for key, value in new_state.items()):
            record.update(new_state)
            changed = True

    # Limpa registros com mais de 60 dias.
    cutoff = now - timedelta(days=60)
    for media_id in list(temperature):
        published = temperature[media_id].get("published_iso")
        if published and datetime.fromisoformat(published) < cutoff:
            del temperature[media_id]
            changed = True

    return changed


def public_temperature(state):
    """Visão pública (sem snapshots) para embutir no HTML."""
    result = {}
    for media_id, record in state.get("temperature", {}).items():
        result[media_id] = {
            key: record[key]
            for key in (
                "early",
                "score",
                "level",
                "prediction",
                "closure_24h",
                "closure_7d",
            )
            if key in record
        }
    return result


def story_coverage(polls, start, stop):
    points = [datetime.fromisoformat(stamp) for stamp in polls]
    before = max(
        (point for point in points if point <= start),
        default=None,
    )
    after = min(
        (point for point in points if point >= stop),
        default=None,
    )

    if before is None or after is None:
        return False

    points = sorted(
        point
        for point in points
        if before <= point <= after
    )

    return all(
        second - first <= timedelta(hours=8)
        for first, second in zip(points, points[1:])
    )


def atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def normalize_state(state):
    """Recalcula splits e campos derivados a partir dos probes gravados.

    Corrige o histórico sem inventar dado: alcance orgânico como soma
    dos formatos (com sobreposição explicitada), engajamento sobre a
    base certa, seguidores perdidos/líquidos, fonte dos cliques,
    visualizações/alcance de story da conta e anotações de saltos.
    """
    weeks = state.get("weeks", {})
    probes_all = state.get("probes", {})
    previous_followers = None
    previous_story_reach = []

    for start in sorted(weeks):
        week = weeks[start]
        metrics = week.setdefault("metrics", {})
        probes = probes_all.get(start, {})
        annotations = []
        verified = MBS_VERIFIED_2026_12_23.get(start, {})
        if "interactions_api" in metrics and isinstance(metrics["interactions_api"], int):
            metrics["interactions"] = metrics["interactions_api"]
        metrics["interactions_source"] = "instagram_insights_api"

        if verified.get("end") == week.get("end"):
            counts = week.setdefault("counts", {})
            for key in ("feed", "feed_owned", "collaborations", "collab_post", "collab_reel", "stories_total"):
                if key in verified:
                    counts[key] = verified[key]
            counts["feed_source"] = "meta_business_suite_verified_2026_12_23"
            if "stories_total" in verified:
                counts["stories_total_source"] = "meta_business_suite_verified_2026_12_23"
            if "viewers" in verified and metrics.get("viewers") is None:
                metrics["viewers"] = verified["viewers"]
                metrics["viewers_source"] = "meta_business_suite_verified"
            if "interactions_mbs" in verified:
                metrics["interactions_mbs_ref"] = verified["interactions_mbs"]

        counts = week.get("counts", {})
        if isinstance(counts.get("post"), int) and isinstance(counts.get("collab_post"), int):
            counts["post_total"] = counts["post"] + counts["collab_post"]
        if isinstance(counts.get("reel"), int) and isinstance(counts.get("collab_reel"), int):
            counts["reel_total"] = counts["reel"] + counts["collab_reel"]

        comp = probes.get("interaction_components") or probes.get("interaction_recheck", {}).get("values", {})
        mbs_ref = metrics.get("interactions_mbs_ref")
        api_interactions = metrics.get("interactions")
        if isinstance(mbs_ref, int) and isinstance(api_interactions, int):
            diff_mbs = api_interactions - mbs_ref
            pct = f"{diff_mbs / mbs_ref * 100:+.2f}%" if mbs_ref else "indefinida"
            metrics["interactions_mbs_difference"] = diff_mbs
            annotations.append(
                f"Interações da Graph API: {api_interactions}; referência Business Suite: "
                f"{mbs_ref} (diferença API − referência: {diff_mbs:+d}, {pct}). "
                "As definições podem divergir. A causa exige validação na Meta."
            )
        else:
            metrics.pop("interactions_mbs_difference", None)
        campaign_context = probes.get("ads_attribution", {}).get("campaign_context")
        if isinstance(campaign_context, dict) and campaign_context.get("status") == "ok":
            week["campaign_context"] = campaign_context
        else:
            week.pop("campaign_context", None)

        split = reconciled_split(metrics, probes)
        week["split"] = split
        for metric, residual in split.get("residual", {}).items():
            if residual != 0:
                annotations.append(f"Detalhamento {metric}: diferença não classificada de {residual}; total da conta preservado.")

        follows = probes.get("follows_and_unfollows", {})
        for lost_key in ("NON_FOLLOWER", "UNFOLLOW", "UNFOLLOWER"):
            if lost_key in follows:
                metrics["lost_followers"] = follows[lost_key]
                break
        if "new_followers" in metrics and "lost_followers" in metrics:
            metrics["net_followers"] = (
                metrics["new_followers"] - metrics["lost_followers"]
            )

        if "profile_clicks" in metrics and not metrics.get(
            "profile_clicks_source"
        ):
            # profile_links_taps nunca foi fonte de clique no link
            # do site (é botão de contato); a fonte gravada é
            # website_clicks.
            metrics["profile_clicks_source"] = "website_clicks"

        attach_ads(
            week["split"],
            probes.get("ads_attribution", {}),
            probes.get("ads_attribution_legacy"),
        )
        reconcile_ads_metrics(week["split"], metrics)
        comparison = week.get("comparison")
        if comparison:
            cm = comparison.get("metrics", {})
            prior = weeks.get(comparison.get("start"), {}).get("metrics", {})
            if not cm.get("followers") and prior.get("followers"):
                cm["engagement_base"] = prior["followers"]
            apply_engagement(cm, comparison.get("split", {"organic": {}, "paid": {}}))
        highlights = week.get("highlights", [])
        content_follows = [
            item["follows"]
            for item in highlights
            if isinstance(item.get("follows"), int)
        ]
        if content_follows:
            week.setdefault("split", {"organic": {}, "paid": {}})
            week["split"]["organic"]["content_follows"] = sum(
                content_follows
            )
            week["split"]["organic"]["content_follows_items"] = len(
                content_follows
            )
        bio_clicks = [
            item["bio_link_clicks"]
            for item in highlights
            if isinstance(item.get("bio_link_clicks"), int)
        ]
        if bio_clicks:
            week.setdefault("split", {"organic": {}, "paid": {}})
            week["split"]["organic"]["bio_link_clicks"] = sum(bio_clicks)
            week["split"]["organic"]["bio_link_clicks_items"] = len(
                bio_clicks
            )
        story_clicks_vals = [
            item["story_clicks"]
            for item in highlights
            if item.get("type") == "story" and isinstance(item.get("story_clicks"), int)
        ]
        if story_clicks_vals:
            week.setdefault("split", {"organic": {}, "paid": {}})
            week["split"]["organic"]["story_link_clicks"] = sum(story_clicks_vals)
            week["split"]["organic"]["story_link_clicks_items"] = len(story_clicks_vals)

        if probes.get("views", {}).get("STORY") is not None:
            metrics["story_views"] = probes["views"]["STORY"]
        if probes.get("reach", {}).get("STORY") is not None:
            metrics["story_reach"] = probes["reach"]["STORY"]

        live_interactions = probes.get("total_interactions", {}).get("LIVE")
        live_comments = probes.get("comments", {}).get("LIVE")
        if live_interactions:
            note = (
                f"Live na semana: {live_interactions} interações"
            )
            if live_comments:
                note += f" e {live_comments} comentários"
            note += (
                " de live entram nos KPIs, sem card correspondente "
                "nos Destaques."
            )
            annotations.append(note)

        anomalies = {}
        story_reach = metrics.get("story_reach")
        if story_reach and len(previous_story_reach) >= 4:
            typical = median(previous_story_reach)
            if typical and story_reach > 3 * typical:
                anomalies["organic_reach"] = {
                    "reason": "story_reach_spike",
                    "story_reach": story_reach,
                    "median_story_reach": round(typical),
                }
                story_views = metrics.get("story_views")
                ratio = (
                    f" Visualizações/alcance de story: "
                    f"{story_views / story_reach:.2f}, contra "
                    "4,56–11,46 nas semanas anteriores e cerca de "
                    "1,3 no bucket AD; mudança que exige validação."
                    if story_views
                    else ""
                )
                annotations.append(
                    "Alcance de story fora da curva: "
                    f"{story_reach} pessoas contra mediana de "
                    f"{round(typical)} nas semanas anteriores."
                    + ratio
                    + " Hipótese a confirmar na Meta: anúncio em "
                    "placement de Stories ou story impulsionado "
                    "classificado no bucket STORY do breakdown "
                    "media_product_type, em vez de AD. Os stories "
                    "orgânicos capturados na semana somam só uma "
                    "fração dessas visualizações. Sem causa "
                    "afirmada; probes reach_by_follow_type e "
                    "views_by_follower_type gravam a evidência "
                    "nas próximas coletas."
                )
        if story_reach:
            previous_story_reach.append(story_reach)

        followers = metrics.get("followers")
        if (
            previous_followers is not None
            and followers is not None
            and "net_followers" in metrics
        ):
            expected = previous_followers + metrics["net_followers"]
            metrics["followers_expected"] = expected
            metrics["followers_diff"] = followers - expected
            if followers != expected:
                annotations.append(
                    "Base de seguidores é captura dentro da semana, "
                    "não fechamento de sábado: base anterior + "
                    f"líquido = {expected}, captura exibida "
                    f"{followers} (diferença de {followers - expected})."
                )
        if followers is not None:
            previous_followers = followers

        if annotations:
            week["annotations"] = annotations
        else:
            week.pop("annotations", None)

        if anomalies:
            week["anomalies"] = anomalies
        else:
            week.pop("anomalies", None)

    return state



def build(state):
    normalize_state(state)
    public = sorted(
        state["weeks"].values(),
        key=lambda row: row["start"],
    )

    packed = json.dumps(
        {
            "weeks": public,
            "temperature": public_temperature(state),
            "updatedAt": state.get("updatedAt"),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).replace("<", "\\u003c")

    source = (
        ROOT / "Dashboard-Redes-Sociais-AutoZone-FY2027.html"
    ).read_text(encoding="utf-8")

    template = (
        '<script id="live-data" type="application/json">'
        '{"weeks":[]}</script>'
    )

    if source.count(template) != 1:
        raise RuntimeError(
            "Marcador de dados do HTML ausente ou duplicado."
        )

    tagged = (
        '<script id="live-data" type="application/json">'
        f"{packed}</script>"
    )

    atomic_write(
        ROOT / "index.html",
        source.replace(template, tagged),
    )


def rank_highlights(highlights, stories):
    top = []
    for kind in ("post", "reel", "story"):
        ranked = sorted(
            (
                entry
                for entry in highlights + stories
                if entry["type"] == kind
            ),
            key=lambda entry: (
                entry.get("views", -1),
                entry["date"],
            ),
            reverse=True,
        )
        top.extend(ranked)
        if kind == "story":
            best = max(
                (
                    item
                    for item in ranked
                    if "story_clicks" in item
                ),
                key=lambda item: item["story_clicks"],
                default=None,
            )
            if best and best not in top:
                top.append(best)
    return top


def week_needs_media_backfill(week):
    highlights = week.get("highlights", [])
    if any(
        h.get("type") in {"post", "reel"}
        and not h.get("collaborative")
        and any(k not in h for k in ("id", "likes", "comments", "shares", "saved"))
        for h in highlights
    ):
        return True
    expected_collab = week.get("counts", {}).get("collaborations") or 0
    captured_collab = sum(1 for h in highlights if h.get("collaborative"))
    return expected_collab > captured_collab and not week.get("collab_highlights_checked")


def weekly_rows(graph, state, account, now, backfill):
    today = now.date()
    current = today - (today.weekday() + 1) % 7 * DAY

    starts = {current - i * WEEK for i in range(3)}
    oldest = current - (backfill - 1) * WEEK

    starts.update(
        current - i * WEEK
        for i in range(backfill)
        if (current - i * WEEK).isoformat() not in state["weeks"]
        or week_needs_media_backfill(state["weeks"].get((current - i * WEEK).isoformat(), {}))
    )

    starts = sorted(
        day
        for day in starts
        if day >= oldest and (today - day).days < 90
    )
    starts_keys = {day.isoformat() for day in starts}
    media_backfill_weeks = sorted(
        wk_key
        for wk_key, week in state["weeks"].items()
        if wk_key not in starts_keys and week_needs_media_backfill(week)
    )
    media_cutoff = min(
        [starts[0], *(date.fromisoformat(wk_key) for wk_key in media_backfill_weeks)]
    )

    feed = {}
    collaborative = None

    try:
        for page in graph.pages(
            f"{account}/media",
            fields="id,caption,media_product_type,permalink,timestamp,media_type,media_url,thumbnail_url,like_count,comments_count",
            limit=100,
        ):
            for item in page:
                day = datetime.fromisoformat(
                    item["timestamp"]
                ).astimezone(ZONE).date()

                if day >= media_cutoff:
                    feed[item["id"]] = (day, item)

    except GraphError as error:
        if error.code not in {10, 100, 200}:
            raise

        graph.missing.add(("conta", "media", error.code))
        feed = None

    # Só considerar a coleta colaborativa se TODAS as páginas responderem.
    # Não inventar zero quando o token/versão não tiver acesso ao endpoint.
    if feed is not None:
        collab_field_sets = (
            "id,caption,media_product_type,permalink,timestamp,media_type,media_url,thumbnail_url,like_count,comments_count",
            "id,timestamp,media_product_type,permalink",
        )
        for collab_fields in collab_field_sets:
            try:
                candidate = {}
                for page in graph.pages(f"{account}/collaborative_media", fields=collab_fields, limit=100):
                    for item in page:
                        day = datetime.fromisoformat(item["timestamp"]).astimezone(ZONE).date()
                        if day >= media_cutoff and item["id"] not in feed:
                            candidate[item["id"]] = (day, item)
                # Validação cruzada do endpoint com a WK16 (três colaborações).
                check_start = date(2026, 12, 13)
                check_end = check_start + WEEK
                if media_cutoff <= check_start and today >= check_end:
                    check_n = sum(check_start <= day < check_end for day, _ in candidate.values())
                    state["collaboration_audit"] = {"checked_week": check_start.isoformat(), "expected": 3, "returned": check_n, "validated": check_n == 3}
                if state.get("collaboration_audit", {}).get("validated"):
                    collaborative = candidate
                else:
                    print("Endpoint colaborativo sem conciliação confirmada; dados próprios preservados.")
                break
            except (GraphError, RuntimeError, KeyError, ValueError) as error:
                if collab_fields == collab_field_sets[-1]:
                    graph.missing.add(("conta", "collaborative_media", getattr(error, "code", None) or 0))
        print("Coleta colaborativa: " + ("endpoint respondeu" if collaborative is not None else "indisponível; preservada coleta própria"))

    for start in starts:
        start_key = start.isoformat()
        stop = start + WEEK
        end = min(stop, today) - DAY
        previous = state["weeks"].get(start_key, {})

        if start >= today:
            continue

        if start < today:
            metrics, probes, split = account_metrics(
                graph,
                account,
                start,
                min(stop, today),
            )
            if not {"views", "reach", "interactions", "comments"} <= metrics.keys():
                print(f"Aviso: totais incompletos na semana {start_key}; mantendo captura anterior, se existente.")
                if previous:
                    continue
            old_ads = state.get("probes", {}).get(start_key, {}).get("ads_attribution")
            legacy = state.get("probes", {}).get(start_key, {}).get("ads_attribution_legacy")
            if legacy or (old_ads and old_ads.get("scope") != "instagram"):
                probes["ads_attribution_legacy"] = legacy or old_ads
            state["probes"][start_key] = probes
        else:
            metrics = previous.get("metrics", {})
            split = previous.get("split", {})

        if start == current:
            metrics["followers"] = state["followers"]
        elif (
            start == current - WEEK
            and now.weekday() == 6
            and now.hour < 6
            and not previous.get("metrics", {}).get("followers_closed")
        ):
            # Fechamento oficial de sábado na primeira execução de domingo (00:05 BRT).
            metrics["followers"] = state["followers"]
            metrics["followers_closed"] = True
        elif previous.get("metrics", {}).get("followers") is not None:
            metrics["followers"] = previous["metrics"]["followers"]
            if previous.get("metrics", {}).get("followers_closed"):
                metrics["followers_closed"] = True

        counts = previous.get("counts", {}).copy()
        if previous.get("end") != end.isoformat():
            for key in ("feed", "feed_owned", "collaborations", "post", "reel", "feed_source", "stories_total", "stories_total_source"):
                counts.pop(key, None)
        highlights = [
            item
            for item in previous.get("highlights", [])
            if item["type"] != "story"
        ]

        if feed is not None:
            contents = [
                item
                for day, item in feed.values()
                if start <= day <= end
            ]

            reels = sum(
                item.get("media_product_type") == "REELS"
                for item in contents
            )

            counts.update(
                feed=len(contents),
                feed_owned=len(contents),
                post=len(contents) - reels,
                reel=reels,
                feed_source="instagram_media_owned_only",
            )
            counts.pop("collaborations", None)
            counts.pop("collab_post", None)
            counts.pop("collab_reel", None)
            counts.pop("post_total", None)
            counts.pop("reel_total", None)
            counts.pop("stories_total", None)
            counts.pop("stories_total_source", None)
            collab_contents = []
            if collaborative is not None:
                collab_contents = [
                    item
                    for day, item in collaborative.values()
                    if start <= day <= end
                ]
                collab_reels = sum(
                    item.get("media_product_type") == "REELS"
                    for item in collab_contents
                )
                collab_posts = len(collab_contents) - collab_reels
                counts.update(
                    feed=len(contents) + len(collab_contents),
                    collaborations=len(collab_contents),
                    collab_post=collab_posts,
                    collab_reel=collab_reels,
                    post_total=(len(contents) - reels) + collab_posts,
                    reel_total=reels + collab_reels,
                    feed_source="instagram_media_and_collaborative_media",
                )

            highlights = [
                captured_media(graph, item)
                for item in contents
            ] + [
                captured_media(graph, item, collaborative=True)
                for item in collab_contents
            ]

        stories = [
            entry
            for entry in state["stories"].values()
            if start_key <= entry["date"] <= end.isoformat()
        ]

        coverage_complete = story_coverage(
            state["polls"], midnight(start), midnight(stop)
        )
        if stories or coverage_complete:
            counts["stories"] = len(stories)

        top = rank_highlights(highlights, stories)

        partial = (
            end < stop - DAY
            or now < midnight(stop) + timedelta(hours=48)
        )

        state["weeks"][start_key] = {
            "start": start_key,
            "end": end.isoformat(),
            "period": "API Meta",
            "label": start.strftime("%d/%m/%y"),
            "source": "Instagram Insights",
            "partial": partial,
            "metrics": metrics,
            "split": split,
            "counts": counts,
            "storiesCaptured": len(stories),
            "storyCoverageComplete": coverage_complete,
            "highlights": top,
        }
        if (collaborative is not None) or previous.get("collab_highlights_checked"):
            state["weeks"][start_key]["collab_highlights_checked"] = True

        if start == current and end < stop - DAY:
            prior_start = start - WEEK
            prior_stop = prior_start + (end - start) + DAY
            prior_metrics, prior_probes, prior_split = account_metrics(graph, account, prior_start, prior_stop)
            prior_counts = {}
            if feed is not None:
                prior_contents = [item for day, item in feed.values() if prior_start <= day < prior_stop]
                prior_reels = sum(item.get("media_product_type") == "REELS" for item in prior_contents)
                prior_counts = {"feed": len(prior_contents), "feed_owned": len(prior_contents), "post": len(prior_contents) - prior_reels, "reel": prior_reels, "feed_source": "instagram_media_owned_only"}
                if collaborative is not None:
                    prior_collab = [item for day, item in collaborative.values() if prior_start <= day < prior_stop]
                    prior_collab_reels = sum(item.get("media_product_type") == "REELS" for item in prior_collab)
                    prior_collab_posts = len(prior_collab) - prior_collab_reels
                    prior_counts.update(
                        feed=len(prior_contents) + len(prior_collab),
                        collaborations=len(prior_collab),
                        collab_post=prior_collab_posts,
                        collab_reel=prior_collab_reels,
                        post_total=(len(prior_contents) - prior_reels) + prior_collab_posts,
                        reel_total=prior_reels + prior_collab_reels,
                        feed_source="instagram_media_and_collaborative_media",
                    )
            state["weeks"][start_key]["comparison"] = {
                "start": prior_start.isoformat(), "end": (prior_stop - DAY).isoformat(),
                "metrics": prior_metrics, "split": prior_split, "counts": prior_counts,
            }

        if partial:
            state["weeks"][start_key]["collectionWarning"] = (
                "Fechamento sujeito a atraso da Meta"
            )

    # Backfill apenas dos cards/métricas de posts (próprios e colaborativos)
    # em semanas fora da janela de conta de 90 dias (ex.: W01–W04), sem
    # alterar métricas de conta já arquivadas.
    if feed is not None and media_backfill_weeks:
        for wk_key in media_backfill_weeks:
            week = state["weeks"][wk_key]
            start = date.fromisoformat(wk_key)
            end = date.fromisoformat(week["end"])
            existing_stories = [
                h for h in week.get("highlights", []) if h.get("type") == "story"
            ]
            existing_collab = [
                h for h in week.get("highlights", []) if h.get("collaborative")
            ]
            owned_items = [
                item for day, item in feed.values() if start <= day <= end
            ]
            new_highlights = [
                captured_media(graph, item) for item in owned_items
            ]
            if collaborative is not None:
                collab_items = [
                    item for day, item in collaborative.values() if start <= day <= end
                ]
                new_highlights.extend(
                    captured_media(graph, item, collaborative=True)
                    for item in collab_items
                )
                week["collab_highlights_checked"] = True
            else:
                new_highlights.extend(existing_collab)
            week["highlights"] = rank_highlights(new_highlights, existing_stories)
        print(f"Backfill de posts/colaborações concluído em {len(media_backfill_weeks)} semanas históricas.")

    normalize_state(state)


def light_collection(graph, state, account, now):
    """Coleta leve opcional: só conteúdos das últimas 48h.

    Atualiza snapshots/temperatura e insere conteúdo novo nos destaques
    da semana corrente. Retorna True se algo mudou (senão, sem commit).
    """
    cutoff = now - timedelta(hours=48)
    entries = []

    for page in graph.pages(
        f"{account}/media",
        fields="id,caption,media_product_type,permalink,timestamp,media_type,media_url,thumbnail_url,like_count,comments_count",
        limit=50,
    ):
        for item in page:
            stamp = datetime.fromisoformat(item["timestamp"]).astimezone(ZONE)
            if stamp >= cutoff:
                entries.append(captured_media(graph, item))
        # A listagem vem da mais nova para a mais antiga.
        if page and datetime.fromisoformat(
            page[-1]["timestamp"]
        ).astimezone(ZONE) < cutoff:
            break

    try:
        for page in graph.pages(
            f"{account}/stories",
            fields="id,timestamp,media_type,media_url,thumbnail_url",
            limit=100,
        ):
            for item in page:
                entry = captured_media(graph, item, story=True)
                record = state["stories"].get(item["id"], {})
                state["stories"][item["id"]] = record | entry
                entries.append(entry)
    except GraphError as error:
        if error.code not in {10, 100, 200}:
            raise
        graph.missing.add(("conta", "stories", error.code))

    changed = record_snapshots(state, entries, now)

    # Conteúdo novo entra nos destaques da semana sem esperar a coleta cheia.
    today = now.date()
    current = today - (today.weekday() + 1) % 7 * DAY
    week = state["weeks"].get(current.isoformat())
    if week is not None:
        known = {item.get("id") for item in week.get("highlights", [])}
        for entry in entries:
            if entry["date"] >= current.isoformat() and entry["id"] not in known:
                week.setdefault("highlights", []).append(entry)
                changed = True

    return changed


def refresh_base_if_actions():
    """Evita coletar sobre head defasado no GitHub Actions.

    Run disparada enquanto outra coleta roda fica na fila com o
    SHA do disparo; quando ela finalmente executa, a run anterior
    já commitou archive.json/index.html novos. Coletar sobre a
    base velha faz o passo de salvar falhar no git pull --rebase
    com conflito (foi o que derrubou a run #56 em 21/12/2026).
    Antes de ler o archive, sincroniza a árvore com origin/main.
    Só no Actions: localmente nunca mexe na árvore do usuário.
    """
    if os.getenv("GITHUB_ACTIONS") != "true":
        return
    try:
        subprocess.run(
            ["git", "fetch", "--quiet", "origin", "main"],
            cwd=ROOT,
            check=True,
            timeout=120,
        )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        remote = subprocess.run(
            ["git", "rev-parse", "FETCH_HEAD"],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        ).stdout.strip()
        if head != remote:
            print(
                f"Base defasada ({head[:7]} -> {remote[:7]}); "
                "sincronizando com origin/main antes de coletar."
            )
            subprocess.run(
                ["git", "reset", "--hard", "--quiet", "FETCH_HEAD"],
                cwd=ROOT,
                check=True,
                timeout=120,
            )
    except (OSError, subprocess.SubprocessError) as error:
        # Sem sincronizar, a coleta ainda pode funcionar se a base
        # estiver atual; não derruba a run por causa disso.
        print(f"Aviso: não foi possível sincronizar a base: {error}")


def audit_recent_insights(graph, state, account, now):
    """Sondagem isolada; só altera evidência, não os KPIs de alcance."""
    current = now.date() - (now.date().weekday() + 1) % 7 * DAY
    for i in (2, 3):
        start = current - i * WEEK
        key = start.isoformat()
        if key not in state["weeks"]:
            continue
        params = {"period": "day", "metric_type": "total_value", "since": int(midnight(start).timestamp()), "until": int(midnight(start + WEEK).timestamp()) - 1}
        try:
            result = graph.insights(account, ["total_interactions", *INTERACTION_COMPONENTS], context="revisão de interações", **params)
            values = {item["name"]: value for item in result if (value := insights_total(item)) is not None}
            if "total_interactions" in values:
                # Guardar nova captura separada: não alterar recortes históricos
                # nem substituir a referência independente sem validação.
                state["probes"].setdefault(key, {})["interaction_recheck"] = {"date": now.isoformat(timespec="seconds"), "values": values}
        except (GraphError, RuntimeError):
            print("Revisão retroativa indisponível; histórico mantido.")
    # Teste exploratório, sem adoção automática: o breakdown precisa
    # representar origem de tráfego e pessoas únicas, não formato/seguidores.
    start = current - WEEK
    params = {"period": "day", "metric_type": "total_value", "since": int(midnight(start).timestamp()), "until": int(midnight(current).timestamp()) - 1}
    evidence = {}
    for metric in ("viewers", "reach"):
        for dimension in ("paid_organic", "media_product_type"):
            try:
                results = graph.insights(account, [metric], context="auditoria alcance", breakdown=dimension, **params)
                buckets = breakdown(results[0]) if results else {}
                evidence[metric + "_" + dimension] = {"status": "returned" if buckets else "unavailable", "buckets": buckets}
            except (GraphError, RuntimeError):
                evidence[metric + "_" + dimension] = {"status": "unavailable"}
    state["probes"].setdefault(start.isoformat(), {})["reach_origin_audit"] = evidence


def main():
    check_reconciliation()
    parser = argparse.ArgumentParser()
    parser.add_argument("--build-only", action="store_true")
    parser.add_argument(
        "--light",
        action="store_true",
        help="Coleta leve opcional: snapshots de conteúdos das últimas 48h",
    )
    parser.add_argument("--discover", action="store_true")
    parser.add_argument(
        "--backfill",
        type=int,
        choices=range(2, 14),
        default=13,
    )

    args = parser.parse_args()
    if not args.build_only:
        refresh_base_if_actions()
    archive = ROOT / "state/archive.json"

    state = (
        json.loads(archive.read_text())
        if archive.exists()
        else {
            "weeks": {},
            "stories": {},
            "polls": [],
            "probes": {},
        }
    )

    if args.build_only:
        persist_highlight_images(state)
        build(state)
        atomic_write(
            archive,
            json.dumps(state, ensure_ascii=False, indent=2) + "\n",
        )
        return

    token = os.getenv("META_TOKEN")
    account = os.getenv("META_IG_ACCOUNT_ID", "")
    version = os.getenv("META_GRAPH_VERSION") or "v27.0"

    if not token or not re.fullmatch(r"v\d+\.\d+", version):
        parser.error(
            "Defina META_TOKEN e use uma versão no formato v27.0."
        )

    graph = Graph(token, version)

    if args.discover:
        for page in graph.pages(
            "me/assigned_instagram_accounts",
            fields="id,username",
        ):
            for item in page:
                print(
                    f'{item.get("username", "Instagram")} '
                    f'· ID {item["id"]}'
                )
        return

    if not re.fullmatch(r"\d+", account):
        parser.error(
            "Defina META_IG_ACCOUNT_ID ou execute --discover "
            "com o token unificado."
        )

    if state.get("account", account) != account:
        parser.error("O histórico existente pertence a outra conta.")

    now = datetime.now(ZONE)
    profile = graph.get(
        account,
        fields="id,username,followers_count",
    )

    state["account"] = profile["id"]
    state["followers"] = integer(profile.get("followers_count"))

    if args.light:
        if light_collection(graph, state, account, now):
            persist_highlight_images(state)
            state["updatedAt"] = now.isoformat(timespec="seconds")
            atomic_write(
                archive,
                json.dumps(state, indent=2, ensure_ascii=False) + "\n",
            )
            build(state)
            print("Coleta leve: snapshots atualizados.")
        else:
            print("Coleta leve: nada mudou.")
        return

    try:
        stories = [
            item
            for page in graph.pages(
                f"{account}/stories",
                fields="id,timestamp,media_type,media_url,thumbnail_url",
                limit=100,
            )
            for item in page
        ]

        for item in stories:
            entry = captured_media(graph, item, story=True)
            record = state["stories"].get(item["id"], {})
            state["stories"][item["id"]] = record | entry

        state["polls"].append(now.isoformat(timespec="seconds"))

    except GraphError as error:
        if error.code not in {10, 100, 200}:
            raise

        graph.missing.add(("conta", "stories", error.code))

    weekly_rows(graph, state, account, now, args.backfill)
    audit_recent_insights(graph, state, account, now)
    backfill_ads_attribution(graph, state)
    # O backfill preenche probes históricos depois da normalização de
    # weekly_rows; normalizar de novo para o split orgânico/pago de
    # seguidores entrar também no archive.json gravado, não só no HTML.
    normalize_state(state)
    persist_highlight_images(state)

    record_snapshots(
        state,
        [
            item
            for week in state["weeks"].values()
            for item in week.get("highlights", [])
        ]
        + list(state["stories"].values()),
        now,
    )

    if not any(
        "views" in row["metrics"]
        for row in state["weeks"].values()
    ):
        if graph.missing:
            print(
                "Consultas recusadas:",
                sorted(graph.missing),
                file=sys.stderr,
            )

        raise RuntimeError(
            "Nenhuma semana retornou visualizações. "
            "Confira o acesso a Insights e a conta."
        )

    state["updatedAt"] = now.isoformat(timespec="seconds")

    atomic_write(
        archive,
        json.dumps(state, indent=2, ensure_ascii=False) + "\n",
    )

    build(state)

    for context, metric, code in sorted(graph.missing):
        print(
            f"Consulta sem acesso ou incompatível: "
            f"{context} / {metric} (Meta {code})"
        )

    probe = state["probes"].get(CHECK_START.isoformat(), {})
    if probe:
        print(
            "Detalhamentos de conciliação registrados "
            "em state/archive.json."
        )

    print(f"Painel atualizado com {len(state['weeks'])} semanas.")


if __name__ == "__main__":
    try:
        main()
    except (GraphError, RuntimeError) as error:
        sys.exit(str(error))

