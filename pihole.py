from argparse import ArgumentParser, Namespace
from contextlib import contextmanager
import logging
import re
import threading
from os import getenv
from pathlib import Path
from typing import Optional
from urllib.parse import quote, urljoin

from docker import DockerClient
from docker.models.containers import Container
import requests
import yaml

from dotenv import load_dotenv

logger = logging.getLogger(__file__)
logging.basicConfig(
    format="%(asctime)s:%(levelname)s:%(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)

MAGIC_COMMENT_GENERATED = "### auto-generated section (next {} lines) ###"
MAGIC_COMMENT_KEEP = "### keep everything below this (DO NOT CHANGE THIS LINE) ###"


def load_or_default(path: Path, default: dict):
    if path.is_file():
        logger.debug(f"Loading old config from {path}")
        with open(path, "r") as f:
            return yaml.safe_load(f)
    else:
        logger.debug(f"Path {path} doesn't exist")
        return default


@contextmanager
def pihole_session(pihole_url: str, pihole_password: str):
    with requests.Session() as session:
        auth_url = urljoin(pihole_url, "/api/auth")
        session.headers.update({"User-Agent": "docker-discover"})
        auth_res = session.post(auth_url, json=dict(password=pihole_password))
        if auth_res.status_code != 200:
            logger.error(
                f"Error during authentication: Code {auth_res.status_code} ({auth_res.content})"
            )
            raise ConnectionError(auth_res.content)

        session.headers.update(dict(sid=session.cookies["sid"]))
        yield session
        session.delete(auth_url)


def urls_from_labels(labels) -> list[str] | None:
    """Extracts subdomains from docker labels.
    Label has to be of shape `traefik.http.routers.(.*).rule`,
    subdomain is found by finding all occurrences of ``Host(`(.*)`)``.

    Args:
        labels (dict[str, str]): The labels of the docker container.

    Returns:
        list[str] | None: List of matching subdomains from label (possibly empty). `None` if label not found.
    """
    label_rule_pattern = re.compile(r"traefik\.http\.routers\.(.*)\.rule")
    traefik_rule = next((k for k in labels if re.match(label_rule_pattern, k)), None)
    if traefik_rule is None:
        logger.debug(
            f"Label '{label_rule_pattern.pattern.replace(r"\.", ".")}' not set"
        )
        return None

    host_pattern = re.compile(r"Host\(`(.*?)`\)")
    rule = labels[traefik_rule]
    matches = re.findall(host_pattern, rule)
    logger.debug(f"Extracted hosts from traefik label: {matches}")
    return matches


def default_urls(container: Container, args: Namespace) -> list[str]:
    name = container.name
    if not name:
        logger.warning(f"Skipping container {container.id} with empty name.")
        return []
    logger.debug(f"Using default domains for {name}")
    return [f"{name}{domain}" for domain in args.default_domain]


def build_config(client: DockerClient, args: Namespace):
    logger.info("Building configs")

    with pihole_session(args.pihole_url, args.pihole_password) as session:
        dnsmasq_config = "misc/dnsmasq_lines"
        dnsmasq_url = urljoin(
            args.pihole_url, f"/api/config/{quote(dnsmasq_config, safe='')}"
        )
        dnsmasq_res = session.get(dnsmasq_url)
        if dnsmasq_res.status_code != 200:
            logger.error(f'Could not get config option "{dnsmasq_config}"')

        dnsmasq_lines = []
        keep = False
        for raw in dnsmasq_res.json()["config"]["misc"]["dnsmasq_lines"]:
            if raw == MAGIC_COMMENT_KEEP:
                keep = True
            if keep:
                dnsmasq_lines.append(raw)

        keep_lines = len(dnsmasq_lines)

        known_hosts = {
            line.split("/")[1]: line.split("/")[2]
            for line in dnsmasq_lines
            if line.startswith("address=/")
        }

        for c in client.containers.list():
            labels = c.labels
            has_traefik_label = labels.get("traefik.enable", False)
            if not has_traefik_label:
                continue
            logger.debug(f"Found container: {c.name}")

            urls = (
                lbl
                if (lbl := urls_from_labels(labels)) is not None
                else default_urls(c, args)
            )

            for url in urls:
                if url not in known_hosts:
                    dnsmasq_lines.insert(0, f"address=/{url}/{args.host_ip}")

        dnsmasq_lines.insert(
            0, MAGIC_COMMENT_GENERATED.format(len(dnsmasq_lines) - keep_lines)
        )

        logger.info("Updating Pihole config")
        patch = session.patch(
            urljoin(args.pihole_url, "/api/config"),
            json={"config": {"misc": {"dnsmasq_lines": dnsmasq_lines}}},
        )
        if patch.status_code == 200:
            logger.info("Pihole configuration update successful!")
        else:
            logger.error(
                f"Error during config update: Code {patch.status_code}: {patch.content}"
            )


def daemon(client, args):
    debounce_timer: Optional[threading.Timer] = None

    logger.info("Starting daemon, generating configs.")
    build_config(client, args)
    logger.info("Listening for container events")
    for e in client.events(decode=True):
        if e["Type"] == "container" and e["Action"] in (
            "start",
            "stop",
            "die",
            "destroy",
        ):
            logger.debug(f"Received container {e["Action"]} event")
            if debounce_timer:
                logger.debug("Cancelling old debounce timer")
                debounce_timer.cancel()
            debounce_timer = threading.Timer(
                args.debounce, lambda: build_config(client, args)
            )
            debounce_timer.start()
            logger.debug(f"Starting debounce timer ({args.debounce}s)")

    logger.error("Lost connection to docker")
    exit(1)


def parse_array_from_env(variable: str):
    content = getenv(variable)
    if not content:
        return []
    parsed = [c.strip() for c in content.split(",")]
    if isinstance(parsed, list):
        if all(isinstance(elem, str) for elem in parsed):
            return parsed
        raise ValueError(
            f"Content of environment variable '{variable}' is not a list of strings"
        )
    else:
        raise ValueError(
            f"Content of environment variable '{variable}' is not a string or list of strings"
        )


if __name__ == "__main__":
    load_dotenv(override=True)

    ap = ArgumentParser(
        prog="pihole-discover.py",
        add_help=False,
        description="""
        """,
    )

    ap.add_argument(
        "mode",
        choices=["daemon", "build"],
        help="Whether to build the configuration only once or every time a container starts/stops/dies/is destroyed",
    )
    ap.add_argument("--help", action="help", help="show this help message and exit")
    ap.add_argument(
        "-d",
        "--default-domain",
        type=str,
        action="append",
        default=parse_array_from_env("DEFAULT_DOMAIN"),
        help="If no rule is explicitly specified on a container, {CONTAINER_NAME}{DEFAULT_DOMAIN} is added to dnsmasq. Can be used multiple times.",
    )
    ap.add_argument(
        "-H",
        "--docker-host",
        type=str,
        default=getenv("DOCKER_HOST"),
        help="The address of the docker host, for example ssh://user@host. Defaults to local socket.",
    )
    ap.add_argument(
        "-h",
        "--host-ip",
        type=str,
        default=getenv("HOST_IP", "127.0.0.1"),
        help="The IP of the docker host, to use in dnsmasq. Defaults to 127.0.0.1.",
    )
    ap.add_argument(
        "-P",
        "--pihole-url",
        type=str,  # TODO: check for URL?
        default=getenv("PIHOLE_URL", "http://localhost"),
        help="The address of the pihole web interface, for example http://pi.hole. Defaults to http://localhost.",
    )
    ap.add_argument(
        "-p",
        "--pihole-password",
        type=str,
        default=getenv("PIHOLE_PASSWORD"),
        help="The app password for the PiHole API.",
    )
    ap.add_argument(
        "--debounce",
        type=int,
        default=getenv("DEBOUNCE_SECONDS", 60),
        help="If using daemon, only regenerate config after this many seconds without new events. Defaults to 60.",
    )
    ap.add_argument("--loglevel", default=getenv("LOGLEVEL", "warning"))

    args = ap.parse_args()

    logger.setLevel(args.loglevel.upper())

    if not args.default_domain:
        logger.warning("No default domain set, will not generate any lines in dnsmasq.")

    try:
        client = (
            DockerClient()
            if args.docker_host is None
            else DockerClient(base_url=args.docker_host)
        )
        logger.info("Connected to docker")
    except Exception as e:
        logger.critical(f"Error connecting to docker: {str(e)}")
        exit(1)

    if args.mode == "build":
        build_config(client, args)
    elif args.mode == "daemon":
        daemon(client, args)
