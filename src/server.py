"""NetMHCIIpan-4.3 MCP Server — DTU Web API Backend

Predicts MHC Class II peptide binding via DTU Health Tech online service.
No local binary needed — works on any platform (macOS/Linux/Windows).

Tools:
  - predict_peptide_binding: Predict MHC-II binding for specific peptides
  - predict_protein_epitopes: Scan protein FASTA for CD4+ T-cell epitopes
  - get_server_info: Server config and supported alleles
"""

from fastmcp import FastMCP
from typing import Optional
import os
import re
import tempfile
import time

import requests
from loguru import logger

DTU_WEBFACE = "https://services.healthtech.dtu.dk/cgi-bin/webface2.fcgi"
DTU_POLL = "https://services.healthtech.dtu.dk/cgi-bin/webface2.cgi"

mcp = FastMCP("NetMHCIIpan-4.3")


# ==============================================================================
# DTU Web API Core
# ==============================================================================

def _submit_and_poll(
    peptides: Optional[str] = None,
    fasta_str: Optional[str] = None,
    allele: str = "DRB1_0101",
    max_wait: int = 180,
) -> str:
    """Submit prediction to DTU NetMHCIIpan and poll for results."""
    files = {}
    data = {
        "configfile": "/var/www/html/services/NetMHCIIpan-4.3/webface.cf",
        "allele": allele,
    }

    tmp_paths = []
    try:
        if fasta_str:
            data["inp"] = "0"
            data["SEQPASTE"] = ""
            tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".fasta", delete=False)
            tmp.write(fasta_str)
            tmp.close()
            tmp_paths.append(tmp.name)
            files["SEQSUB"] = ("input.fasta", open(tmp.name, "rb"), "text/plain")
        elif peptides:
            data["inp"] = "1"
            data["SEQPASTE"] = ""
            tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".pep", delete=False)
            tmp.write(peptides)
            tmp.close()
            tmp_paths.append(tmp.name)
            files["PEPSUB"] = ("input.pep", open(tmp.name, "rb"), "text/plain")

        resp = requests.post(DTU_WEBFACE, data=data, files=files, allow_redirects=False, timeout=60)

        for f in files.values():
            f[1].close()
    finally:
        for p in tmp_paths:
            try:
                os.unlink(p)
            except OSError:
                pass

    if resp.status_code not in (301, 302):
        return resp.text

    redirect_url = resp.headers.get("Location", "")
    if not redirect_url:
        return resp.text

    if redirect_url.startswith("/"):
        redirect_url = f"https://services.healthtech.dtu.dk{redirect_url}"

    jobid_match = re.search(r"jobid=([A-F0-9]+)", redirect_url)
    if not jobid_match:
        return f"Error: Could not extract jobid from: {redirect_url}"

    jobid = jobid_match.group(1)
    logger.info(f"DTU job submitted: {jobid}")

    poll_url = f"{DTU_POLL}?jobid={jobid}&wait=20"
    elapsed = 0
    poll_interval = 5

    while elapsed < max_wait:
        time.sleep(poll_interval)
        elapsed += poll_interval

        resp = requests.get(poll_url, timeout=60)
        html = resp.text

        if "-----" in html and ("Rank" in html or "Score" in html or "IC50" in html):
            return html
        if "Error" in html and "<pre>" in html:
            return html
        if "queued" in html.lower() or "running" in html.lower():
            logger.info(f"DTU job {jobid}: still running ({elapsed}s)...")
            continue
        if "<pre>" in html:
            return html

    return f"Error: Job {jobid} timed out after {max_wait}s"


def _parse_html_results(html: str) -> list:
    """Parse NetMHCIIpan results from DTU HTML response.

    NetMHCIIpan-4.3 output columns (after '---' separator):
    Pos  MHC  Peptide  Of  Core  Core_Rel  Inverted  Identity  Score_EL  %Rank_EL  Exp_Bind  [BindLevel]
    Index: 0    1       2   3     4         5         6         7         8          9          10          11
    """
    predictions = []
    in_data = False

    for line in html.split("\n"):
        clean = re.sub(r"<[^>]+>", "", line).strip()
        if not clean:
            continue

        if clean.startswith("---"):
            in_data = True
            continue

        if in_data and clean:
            parts = clean.split()
            # Need at least 10 parts: Pos MHC Peptide Of Core Core_Rel Inverted Identity Score_EL Rank_EL
            if len(parts) >= 10:
                try:
                    pos = int(parts[0])
                except (ValueError, IndexError):
                    in_data = False
                    continue

                try:
                    exp_bind = parts[10] if len(parts) > 10 else "NA"
                    pred = {
                        "pos": pos,
                        "allele": parts[1],
                        "peptide": parts[2],
                        "of": parts[3],
                        "core": parts[4],
                        "core_rel": float(parts[5]),
                        "identity": parts[7],
                        "score_el": float(parts[8]),
                        "rank_el": float(parts[9]),
                        "exp_bind": None if exp_bind == "NA" else float(exp_bind),
                    }

                    if len(parts) >= 12 and parts[11] in ("SB", "WB"):
                        pred["bind_level"] = parts[11]

                    predictions.append(pred)
                except (ValueError, IndexError):
                    continue

    return predictions


# ==============================================================================
# MCP Tools
# ==============================================================================

@mcp.tool()
def predict_peptide_binding(
    peptides: str,
    allele: str = "DRB1_0101",
    rank_threshold: float = 10.0,
) -> dict:
    """Predict MHC Class II binding for specific peptide sequences.

    Calls DTU NetMHCIIpan-4.3 web service. Predicts CD4+ T-cell epitopes.
    Results typically arrive in 10-60 seconds.

    Args:
        peptides: Comma-separated peptide sequences (15-mers recommended for MHC-II).
                  Example: "AAAGAEAGKATTQKA,PKYVKQNTLKLAT"
        allele: MHC-II allele, comma-separated for multiple.
                HLA-DR: "DRB1_0101", "DRB1_0301", "DRB1_0401", "DRB1_0701", "DRB1_1501"
                HLA-DQ: "DQA10102-DQB10602"
                HLA-DP: "DPA10103-DPB10101"
                Mouse:  "H-2-IAb", "H-2-IAd"
                Default: "DRB1_0101" (most common Caucasian HLA-DR allele)
        rank_threshold: Report peptides with %Rank_EL below this value.
                        <=2% = strong binder (SB), <=10% = weak binder (WB)

    Returns:
        Dict with summary per allele, filtered predictions sorted by rank, and counts.
    """
    pep_input = "\n".join(p.strip() for p in peptides.replace(",", "\n").split("\n") if p.strip())

    try:
        html = _submit_and_poll(peptides=pep_input, allele=allele)
    except requests.RequestException as e:
        return {"status": "error", "error": f"DTU request failed: {e}"}

    if html.startswith("Error:"):
        return {"status": "error", "error": html}

    all_preds = _parse_html_results(html)
    if not all_preds:
        return {
            "status": "error",
            "error": "No predictions returned. Check allele format (e.g. DRB1_0101) and peptide sequences.",
            "raw_preview": html[:500] if html else "",
        }

    return _build_result(all_preds, rank_threshold)


@mcp.tool()
def predict_protein_epitopes(
    fasta: str,
    allele: str = "DRB1_0101",
    rank_threshold: float = 10.0,
) -> dict:
    """Scan protein sequence(s) for MHC Class II epitopes (CD4+ T-cell epitopes).

    Digests input protein into overlapping 15-mer peptides and predicts MHC-II binding.
    Use for immunogenicity screening of therapeutic antibodies or other biologics.

    Immunogenicity note: MHC-II (CD4+) epitopes drive anti-drug antibody (ADA) formation.
    Complement with netMHCpan_mcp (MHC-I / CD8+) for a complete immunogenicity profile.

    Args:
        fasta: FASTA format string with protein sequence(s).
               Example: ">VH_chain\\nEVQLVESGGGLVQPGGSLRLSCAAS..."
               For file input, read the file first and pass contents here.
        allele: MHC-II allele(s), comma-separated.
                Common 5-allele DRB1 panel: "DRB1_0101,DRB1_0301,DRB1_0401,DRB1_0701,DRB1_1501"
                ⚠️ For therapeutic antibody immunogenicity screening, use the full
                5-allele panel above — single allele gives incomplete CD4+ coverage.
                Default: "DRB1_0101"
        rank_threshold: Report peptides with %Rank_EL below this value (default 10.0).

    Returns:
        Dict with summary per allele, filtered predictions sorted by rank, and counts.
    """
    warnings = []
    if "," not in allele:
        warnings.append(
            f"Single allele '{allele}' covers only a fraction of the global population. "
            "For therapeutic immunogenicity screening, use the 5-allele DRB1 panel: "
            "DRB1_0101,DRB1_0301,DRB1_0401,DRB1_0701,DRB1_1501"
        )
    try:
        html = _submit_and_poll(fasta_str=fasta, allele=allele)
    except requests.RequestException as e:
        return {"status": "error", "error": f"DTU request failed: {e}"}

    if html.startswith("Error:"):
        return {"status": "error", "error": html}

    all_preds = _parse_html_results(html)
    if not all_preds:
        return {
            "status": "error",
            "error": "No predictions returned. Check FASTA format and allele.",
            "raw_preview": html[:500] if html else "",
        }

    result = _build_result(all_preds, rank_threshold)
    if warnings:
        result["warnings"] = warnings
    return result


@mcp.tool()
def get_server_info() -> dict:
    """Get NetMHCIIpan MCP server info, supported alleles, and usage examples."""
    return {
        "status": "success",
        "server_name": "NetMHCIIpan-4.3 MCP Server (DTU Web API)",
        "version": "2.0.0",
        "backend": "DTU Health Tech online service (no local binary required)",
        "netmhciipan_version": "4.3",
        "molecule_type": "MHC Class II (CD4+ T-cell epitopes)",
        "complementary_tool": "netMHCpan_mcp — MHC Class I (CD8+ T-cell epitopes)",
        "default_allele": "DRB1_0101",
        "common_hla_dr_alleles": [
            "DRB1_0101", "DRB1_0301", "DRB1_0401", "DRB1_0404",
            "DRB1_0701", "DRB1_0801", "DRB1_1101", "DRB1_1301", "DRB1_1501",
        ],
        "common_hla_dq_alleles": [
            "DQA10102-DQB10602", "DQA10301-DQB10302",
            "DQA10501-DQB10201", "DQA10501-DQB10301",
        ],
        "common_hla_dp_alleles": [
            "DPA10103-DPB10101", "DPA10103-DPB10201",
            "DPA10201-DPB10101", "DPA10201-DPB10501",
        ],
        "tools": [
            "predict_peptide_binding — direct peptide MHC-II binding prediction",
            "predict_protein_epitopes — scan FASTA protein for CD4+ epitopes",
            "get_server_info — this tool",
        ],
        "thresholds": {
            "strong_binder": "%Rank_EL <= 2",
            "weak_binder": "%Rank_EL <= 10",
        },
        "typical_peptide_length": "15-mers (MHC-II groove accommodates 13-25 aa)",
        "notes": [
            "DTU server has rate limits; split large batches into chunks",
            "Results typically arrive in 10-60 seconds",
            "Free for academic/non-commercial use (DTU Health Tech license)",
            "For therapeutic Ab immunogenicity: use 5-allele DRB1 panel covering >95% population",
        ],
    }


# ==============================================================================
# Helpers
# ==============================================================================

def _build_result(all_preds: list, rank_threshold: float) -> dict:
    """Build structured result from parsed predictions."""
    strong = [p for p in all_preds if p["rank_el"] <= 2.0]
    weak = [p for p in all_preds if 2.0 < p["rank_el"] <= 10.0]
    filtered = [p for p in all_preds if p["rank_el"] <= rank_threshold]
    filtered.sort(key=lambda x: x["rank_el"])

    allele_summary = {}
    for p in all_preds:
        al = p["allele"]
        if al not in allele_summary:
            allele_summary[al] = {"total": 0, "strong_binders": 0, "weak_binders": 0}
        allele_summary[al]["total"] += 1
        if p["rank_el"] <= 2.0:
            allele_summary[al]["strong_binders"] += 1
        elif p["rank_el"] <= 10.0:
            allele_summary[al]["weak_binders"] += 1

    return {
        "status": "success",
        "summary": allele_summary,
        "predictions": filtered,
        "total_predictions": len(all_preds),
        "strong_binders": len(strong),
        "weak_binders": len(weak),
        "filtered_count": len(filtered),
        "rank_threshold": rank_threshold,
    }


if __name__ == "__main__":
    logger.info("Starting NetMHCIIpan-4.3 MCP Server (DTU Web API backend)")
    mcp.run()
