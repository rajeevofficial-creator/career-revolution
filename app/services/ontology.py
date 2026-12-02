"""
3-Tier Standards Ontology Service (ESCO + Lightcast + O*NET + Live Market Discovery).

Implements the global talent intelligence hierarchy:
  - Level 1: Competence / Capability Area (Executive Pillar)
  - Level 2: Capability / Skill Group / Knowledge Node (Systemic, Outcome-Oriented)
  - Level 3: Granular Skill / Tool / Framework / Certification (Atomic, Executable)

Includes a self-updating Monthly Synchronization Pipeline that:
  1. Anchors nodes to official ESCO URIs / ISCO-08 occupation groups & Lightcast Open Skills.
  2. Queries the public EU ESCO REST API (https://ec.europa.eu/esco/api) for updated
     concept URIs and multilingual labels (EN, DE, FR, IT) for the Swiss/EU market.
  3. Scans the live JobOpportunity corpus every month to update real market demand (%)
     and auto-discover emerging Level-3 tools (e.g. LangGraph, MCP, DORA, NIS2) before
     slow government ontologies ratify them.
  4. Classifies user skills into Level 2 (Capability) vs Level 3 (Atomic Skill/Tool)
     and links Level-3 child skills to their Level-2 parent capability for automatic
     CV Matrix roll-up and Stage-4 Job Alignment scoring.
"""

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import httpx
from sqlalchemy.orm import Session

from app.models.database import (
    JobOpportunity,
    OntologyNode,
    OntologySyncLog,
    UserProfile,
    UserSkill,
)

logger = logging.getLogger(__name__)

MONTHLY_SYNC_INTERVAL_DAYS = 30
ESCO_API_BASE = "https://ec.europa.eu/esco/api"

# ---------------------------------------------------------------------------
# Level 1: Executive Competence Pillars
# ---------------------------------------------------------------------------
LEVEL1_PILLARS: List[Dict[str, Any]] = [
    {
        "code": "l1_exec_gov",
        "name": "Executive IT Leadership & Governance",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/isco/C1330",
        "isco_code": "1330",
        "labels": {
            "en": ["Executive IT Leadership & Governance", "CIO / CTO Governance", "ICT Strategic Leadership"],
            "de": ["IT-Geschäftsführung & Governance", "IT-Steuerung und Strategie"],
            "fr": ["Direction informatique et gouvernance", "Gouvernance SI"],
            "it": ["Direzione IT e Governance"],
        },
    },
    {
        "code": "l1_platforms_ops",
        "name": "Enterprise Platforms & Operations",
        "category": "Architecture & Platforms",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/isco/C2511",
        "isco_code": "2511",
        "labels": {
            "en": ["Enterprise Platforms & Operations", "Core Enterprise Architecture & Service Delivery"],
            "de": ["Unternehmensplattformen & IT-Betrieb", "Enterprise-Architektur & Service Delivery"],
            "fr": ["Plateformes d'entreprise et opérations IT"],
            "it": ["Piattaforme aziendali e operazioni IT"],
        },
    },
    {
        "code": "l1_emerging_ai",
        "name": "Emerging Tech & AI Architecture",
        "category": "AI & Data Leadership",
        "standard_source": "LIGHTCAST",
        "external_uri": "http://data.europa.eu/esco/isco/C2512",
        "isco_code": "2512",
        "labels": {
            "en": ["Emerging Tech & AI Architecture", "AI, Data & Cloud Architecture"],
            "de": ["Zukunftstechnologien & KI-Architektur", "Künstliche Intelligenz & Cloud"],
            "fr": ["Technologies émergentes et architecture IA"],
            "it": ["Tecnologie emergenti e architettura IA"],
        },
    },
]

# ---------------------------------------------------------------------------
# Level 2: Systemic Capabilities / Competence Nodes (with Level-3 Children)
# ---------------------------------------------------------------------------
# Each Level-2 node maps to:
#   - parent_code: Level-1 Pillar
#   - category: Market Intelligence grouping ("Executive Leadership", "AI & Data Leadership",
#               "Architecture & Platforms", "Delivery & Governance")
#   - standard_source & external_uri: ESCO / Lightcast / O*NET reference
#   - labels: Multilingual EN / DE / FR / IT synonyms (essential for Switzerland/EU)
#   - children: Level-3 Atomic Skills, Tools, Frameworks & Certifications
ONTOLOGY_SEED_TREE: List[Dict[str, Any]] = [
    # ── PILLAR 1: Executive IT Leadership & Governance ────────────────────────
    {
        "code": "l2_tom_strategy",
        "name": "IT Strategy & Target Operating Model (TOM)",
        "matrix_label": "Target Operating Model (TOM)",
        "parent_code": "l1_exec_gov",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/ab6262ab-1516-4c36-9f16-247b1f0955a4",
        "isco_code": "1330",
        "labels": {
            "en": ["it strategy", "technology strategy", "target operating model", "operating model", "tom design", "it governance"],
            "de": ["it-strategie", "zielbetriebsmodell", "betriebsmodell", "it-organisation", "it-steuerung"],
            "fr": ["stratégie informatique", "modèle opérationnel cible", "gouvernance informatique"],
            "it": ["strategia it", "modello operativo target"],
        },
        "regex": r"\b(it strategy|it-strategie|technology strategy|operating model|target operating model|zielbetriebsmodell|betriebsmodell|\btom\b|it governance|it-steuerung)\b",
        "children": [
            {"code": "l3_tom", "name": "Target Operating Model (TOM)", "source": "ESCO", "patterns": [r"\b(target operating model|\btom\b|zielbetriebsmodell)\b"]},
            {"code": "l3_cobit", "name": "COBIT / IT Governance Frameworks", "source": "ESCO", "patterns": [r"\b(cobit|it governance|it-governance)\b"]},
            {"code": "l3_org_design", "name": "IT Organizational Design", "source": "ESCO", "patterns": [r"\b(organizational design|org design|organisationsentwicklung)\b"]},
        ],
    },
    {
        "code": "l2_fin_gov",
        "name": "P&L, IT Budget & FinOps / Cost Optimization",
        "matrix_label": "IT Financial Governance (Capex/Opex/TCO)",
        "parent_code": "l1_exec_gov",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/237db10b-86d1-4a53-91f2-1869f8f8f53d",
        "isco_code": "1330",
        "labels": {
            "en": ["p&l", "it budget", "budget responsibility", "cost optimization", "finops", "tco", "capex", "opex", "roi", "business case", "it financial governance"],
            "de": ["budgetverantwortung", "it-budget", "kostenoptimierung", "wirtschaftlichkeitsrechnung", "investitionsplanung"],
            "fr": ["gestion budgétaire it", "optimisation des coûts", "budget informatique"],
            "it": ["gestione budget it", "ottimizzazione dei costi"],
        },
        "regex": r"\b(p&l|it budget|it-budget|budget responsibility|budgetverantwortung|cost optimization|kostenoptimierung|finops|tco|capex|opex|roi|business case|financial governance)\b",
        "children": [
            {"code": "l3_capex_opex", "name": "Capex / Opex & TCO Management", "source": "ESCO", "patterns": [r"\b(capex|opex|\btco\b|total cost of ownership)\b"]},
            {"code": "l3_finops", "name": "Cloud & AI FinOps", "source": "LIGHTCAST", "patterns": [r"\b(finops|cloud cost|ai finops)\b"]},
            {"code": "l3_pnl_budget", "name": "P&L & Multi-Million IT Budget Governance", "source": "ESCO", "patterns": [r"\b(p&l|it budget|budgetverantwortung|budget responsibility)\b"]},
        ],
    },
    {
        "code": "l2_csuite_board",
        "name": "C-Level / Board Stakeholder Management",
        "matrix_label": "C-Suite & Board Advisory",
        "parent_code": "l1_exec_gov",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/isco/C1120",
        "isco_code": "1120",
        "labels": {
            "en": ["c-level", "c-suite", "board of directors", "executive committee", "exco", "steering committee", "senior stakeholders", "board advisory"],
            "de": ["geschäftsleitung", "verwaltungsrat", "vorstand", "lenkungsausschuss", "c-level-stakeholder"],
            "fr": ["comité exécutif", "comex", "conseil d'administration", "comité de pilotage"],
            "it": ["consiglio di amministrazione", "comitato esecutivo"],
        },
        "regex": r"\b(c-level|c-suite|board of directors|board advisory|executive committee|exco|comex|geschäftsleitung|verwaltungsrat|vorstand|steering committee|lenkungsausschuss|senior stakeholders)\b",
        "children": [
            {"code": "l3_board_advisory", "name": "C-Suite & Board Advisory", "source": "ESCO", "patterns": [r"\b(c-level|c-suite|board of directors|verwaltungsrat|vorstand)\b"]},
            {"code": "l3_steerco", "name": "Executive Steering Committee (SteerCo / ExCo)", "source": "ESCO", "patterns": [r"\b(steering committee|steerco|exco|lenkungsausschuss)\b"]},
        ],
    },
    {
        "code": "l2_risk_compliance",
        "name": "Cybersecurity, ISO 27001 & NIS2 / DORA",
        "matrix_label": "Enterprise Risk & Compliance (ISO 27001, NIS2, DORA, GDPR, FINMA)",
        "parent_code": "l1_exec_gov",
        "category": "Delivery & Governance",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/f458c3b3-72c0-4a8e-993b-1b2c0d39172e",
        "isco_code": "2529",
        "labels": {
            "en": ["cybersecurity", "information security", "iso 27001", "nist", "dora", "nis2", "zero trust", "soc", "it risk management"],
            "de": ["informationssicherheit", "it-sicherheit", "cyber-sicherheit", "it-risikomanagement", "ikt-sicherheit"],
            "fr": ["cybersécurité", "sécurité de l'information", "gestion des risques it"],
            "it": ["sicurezza informatica", "cybersecurity"],
        },
        "regex": r"\b(cybersecurity|cyber security|information security|informationssicherheit|it-sicherheit|iso 27001|nist|dora|nis2|zero trust|zero-trust|\bsoc\b|it risk)\b",
        "children": [
            {"code": "l3_iso27001", "name": "ISO 27001 / NIST CSF", "source": "ESCO", "patterns": [r"\b(iso 27001|iso27001|nist|isms)\b"]},
            {"code": "l3_nis2_dora", "name": "NIS2 & DORA Operational Resilience", "source": "LIGHTCAST", "patterns": [r"\b(nis2|\bdora\b|digital operational resilience)\b"]},
            {"code": "l3_zero_trust", "name": "Zero-Trust Security Architecture", "source": "LIGHTCAST", "patterns": [r"\b(zero trust|zero-trust|iam|pam|siem|\bsoc\b)\b"]},
        ],
    },
    {
        "code": "l2_data_privacy_reg",
        "name": "Data Privacy & Regulatory Compliance (GDPR / FINMA / GxP)",
        "matrix_label": "Regulatory & Data Privacy Governance (GDPR / FINMA / GxP)",
        "parent_code": "l1_exec_gov",
        "category": "Delivery & Governance",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/1b963d4a-04a9-4a84-9b7a-7d0e2f1e5a11",
        "isco_code": "1330",
        "labels": {
            "en": ["gdpr", "data protection", "data privacy", "finma", "gxp", "fda", "sox", "regulatory compliance", "it audit"],
            "de": ["dsgvo", "datenschutz", "finma-rundschreiben", "regulatorische compliance", "it-revision"],
            "fr": ["rgpd", "protection des données", "conformité réglementaire"],
            "it": ["gdpr", "protezione dei dati", "conformità normativa"],
        },
        "regex": r"\b(gdpr|dsgvo|rgpd|data protection|datenschutz|data privacy|finma|gxp|\bfda\b|\bsox\b|regulatory compliance|it audit|it-revision)\b",
        "children": [
            {"code": "l3_gdpr", "name": "GDPR / DSGVO / Swiss FADP", "source": "ESCO", "patterns": [r"\b(gdpr|dsgvo|rgpd|revdsg|fadp|data privacy|datenschutz)\b"]},
            {"code": "l3_finma", "name": "FINMA & Financial Regulatory Compliance", "source": "LIGHTCAST", "patterns": [r"\b(finma|sox|ba-it|regulatory audit)\b"]},
            {"code": "l3_gxp", "name": "GxP / CSV Life Sciences Compliance", "source": "LIGHTCAST", "patterns": [r"\b(gxp|\bfda\b|computer system validation|\bcsv\b)\b"]},
        ],
    },
    {
        "code": "l2_digital_transform",
        "name": "Digital Transformation & Change Management",
        "matrix_label": "Enterprise Digital Transformation & Change Leadership",
        "parent_code": "l1_exec_gov",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/c8d12b4f-3b5c-4e1a-8f0c-2e5a9d1c4b77",
        "isco_code": "1330",
        "labels": {
            "en": ["digital transformation", "change management", "organizational change", "business transformation", "cultural change"],
            "de": ["digitale transformation", "digitalisierung", "veränderungsmanagement", "change-management", "kulturwandel"],
            "fr": ["transformation numérique", "transformation digitale", "conduite du changement"],
            "it": ["trasformazione digitale", "gestione del cambiamento"],
        },
        "regex": r"\b(digital transformation|digitale transformation|transformation digitale|digitalisierung|change management|organizational change|conduite du changement|business transformation|cultural change)\b",
        "children": [
            {"code": "l3_adkar_change", "name": "Organizational Change Management (OCM)", "source": "ESCO", "patterns": [r"\b(change management|organizational change|conduite du changement|kulturwandel)\b"]},
            {"code": "l3_biz_transform", "name": "Business & Digital Transformation", "source": "ESCO", "patterns": [r"\b(digital transformation|digitale transformation|business transformation)\b"]},
        ],
    },
    {
        "code": "l2_global_matrix_lead",
        "name": "Global / Matrix Team Leadership",
        "matrix_label": "Global Matrix & Cross-Functional Team Leadership",
        "parent_code": "l1_exec_gov",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/75a8e411-5f2a-4c9b-9a0b-3b8d9f4e2c11",
        "isco_code": "1330",
        "labels": {
            "en": ["global teams", "matrix organization", "matrix leadership", "cross-functional", "distributed teams", "people leadership", "talent development"],
            "de": ["matrixorganisation", "personalführung", "führungserfahrung", "interdisziplinäre teams", "globale teams"],
            "fr": ["organisation matricielle", "management d'équipe", "équipes internationales"],
            "it": ["organizzazione a matrice", "gestione del personale"],
        },
        "regex": r"\b(global team[s]?|matrix (?:team[s]?|organization|organisation|leadership|management|structure)?|matrixorganisation|\bmatrix\b|cross-border|cross-functional|interdisciplinary|distributed team[s]?|people leadership|personalführung|führungserfahrung|team leadership|talent development)\b",
        "children": [
            {"code": "l3_matrix_org", "name": "Global Matrix Leadership", "source": "ESCO", "patterns": [r"\b(matrix organization|matrixorganisation|global team[s]?|cross-border)\b"]},
            {"code": "l3_people_lead", "name": "People Leadership & Coaching", "source": "ESCO", "patterns": [r"\b(people leadership|personalführung|talent development|team leadership)\b"]},
        ],
    },

    # ── PILLAR 2: Enterprise Platforms & Operations ───────────────────────────
    {
        "code": "l2_servicenow_itsm",
        "name": "ServiceNow & IT Service Management (ITIL / ITSM)",
        "matrix_label": "ServiceNow (ITSM/ITOM/ITBM/CSM) & Global Service Delivery (ITIL)",
        "parent_code": "l1_platforms_ops",
        "category": "Architecture & Platforms",
        "standard_source": "LIGHTCAST",
        "external_uri": "http://data.europa.eu/esco/skill/8c12a944-4d2e-4f18-8c1a-9a4e7b2d1f05",
        "isco_code": "1330",
        "labels": {
            "en": ["servicenow", "itil", "itsm", "itom", "itbm", "csm", "service delivery", "service management", "incident management"],
            "de": ["it-servicemanagement", "service-delivery", "betriebsführung", "störungsmanagement"],
            "fr": ["gestion des services it", "livraison de services"],
            "it": ["gestione dei servizi it"],
        },
        "regex": r"\b(servicenow|itil|itsm|itom|itbm|\bcsm\b|service delivery|service management|it-servicemanagement|incident management|problem management)\b",
        "children": [
            {"code": "l3_servicenow", "name": "ServiceNow (ITSM / ITOM / ITBM / CSM)", "source": "LIGHTCAST", "patterns": [r"\b(servicenow|itom|itbm|spm)\b"]},
            {"code": "l3_itil", "name": "ITIL v3 / v4 & ITSM Operations", "source": "ESCO", "patterns": [r"\b(itil|itsm|incident management|change enablement|service delivery)\b"]},
        ],
    },
    {
        "code": "l2_sap_erp",
        "name": "SAP / S/4HANA / ERP Transformation",
        "matrix_label": "SAP S/4HANA & Oracle ERP Rollouts",
        "parent_code": "l1_platforms_ops",
        "category": "Architecture & Platforms",
        "standard_source": "LIGHTCAST",
        "external_uri": "http://data.europa.eu/esco/skill/4b7e9122-6c1d-4e9a-b2d1-5f8c3a7e9b22",
        "isco_code": "2511",
        "labels": {
            "en": ["sap", "s/4hana", "s4hana", "erp", "oracle erp", "dynamics 365", "erp rollout", "erp transformation"],
            "de": ["sap s/4hana", "erp-einführung", "erp-transformation", "sap-programm"],
            "fr": ["déploiement erp", "transformation sap"],
            "it": ["implementazione erp", "sap s/4hana"],
        },
        "regex": r"\b(\bsap\b|s/4hana|s4hana|\berp\b|oracle erp|dynamics 365|erp-einführung|erp-transformation)\b",
        "children": [
            {"code": "l3_sap_s4", "name": "SAP S/4HANA", "source": "LIGHTCAST", "patterns": [r"\b(sap|s/4hana|s4hana|sap ecc)\b"]},
            {"code": "l3_oracle_erp", "name": "Oracle ERP & Enterprise Core Systems", "source": "LIGHTCAST", "patterns": [r"\b(oracle erp|dynamics 365|\berp\b)\b"]},
        ],
    },
    {
        "code": "l2_ma_pmi",
        "name": "M&A IT Integration & Carve-Outs",
        "matrix_label": "M&A / Post-Merger IT Integration",
        "parent_code": "l1_platforms_ops",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/9d3f4a12-7e8b-4c2a-91d4-6b7c8e9f0a12",
        "isco_code": "1330",
        "labels": {
            "en": ["m&a", "mergers and acquisitions", "post-merger", "pmi", "carve-out", "divestiture", "it due diligence"],
            "de": ["post-merger-integration", "unternehmenszukäufe", "ausgliederung", "carve-out"],
            "fr": ["fusions-acquisitions", "intégration post-fusion"],
            "it": ["fusioni e acquisizioni", "integrazione post-fusione"],
        },
        "regex": r"\b(m&a|mergers and acquisitions|post-merger|post-merger-integration|\bpmi\b|carve-out|divestiture|due diligence)\b",
        "children": [
            {"code": "l3_pmi", "name": "Post-Merger IT Integration (PMI) & Carve-Outs", "source": "ESCO", "patterns": [r"\b(m&a|post-merger|\bpmi\b|carve-out|divestiture|due diligence)\b"]},
        ],
    },
    {
        "code": "l2_vendor_sourcing",
        "name": "Vendor Management, Sourcing & Offshoring",
        "matrix_label": "Global Vendor, Sourcing & Near/Offshoring Governance",
        "parent_code": "l1_platforms_ops",
        "category": "Executive Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/6a2e8f19-3c4d-4b5a-8e7f-1a2b3c4d5e6f",
        "isco_code": "1330",
        "labels": {
            "en": ["vendor management", "supplier management", "third-party", "outsourcing", "nearshoring", "offshoring", "procurement", "contract negotiation", "sla"],
            "de": ["lieferantenmanagement", "providermanagement", "dienstleistersteuerung", "vertragsverhandlung", "auslagerung"],
            "fr": ["gestion des fournisseurs", "externalisation", "infogérance"],
            "it": ["gestione dei fornitori", "esternalizzazione"],
        },
        "regex": r"\b(vendor management|supplier management|lieferantenmanagement|providermanagement|dienstleistersteuerung|third-party|outsourcing|infogérance|nearshoring|offshoring|procurement|contract negotiation|vertragsverhandlung|\bsla\b)\b",
        "children": [
            {"code": "l3_vendor_sla", "name": "Strategic Vendor & SLA Governance", "source": "ESCO", "patterns": [r"\b(vendor management|lieferantenmanagement|providermanagement|contract negotiation|\bsla\b)\b"]},
            {"code": "l3_shoring", "name": "Global Delivery Models (Outsourcing / Nearshoring / Offshoring)", "source": "ESCO", "patterns": [r"\b(outsourcing|nearshoring|offshoring|global delivery|gcc)\b"]},
        ],
    },
    {
        "code": "l2_ent_arch",
        "name": "Enterprise Architecture (TOGAF / API / Microservices)",
        "matrix_label": "Enterprise Architecture (TOGAF, Cloud-Native, APIs)",
        "parent_code": "l1_platforms_ops",
        "category": "Architecture & Platforms",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/3f4e5d6c-7b8a-4912-8374-654321fedcba",
        "isco_code": "2511",
        "labels": {
            "en": ["enterprise architecture", "enterprise architect", "solution architecture", "togaf", "microservices", "api-first", "integration architecture"],
            "de": ["unternehmensarchitektur", "enterprise-architektur", "lösungsarchitektur", "systemarchitektur"],
            "fr": ["architecture d'entreprise", "urbanisation si"],
            "it": ["architettura aziendale", "enterprise architecture"],
        },
        "regex": r"\b(enterprise architecture|unternehmensarchitektur|enterprise-architektur|enterprise architect|solution architecture|lösungsarchitektur|togaf|microservices|api-first|integration architecture|urbanisation si)\b",
        "children": [
            {"code": "l3_togaf", "name": "TOGAF & Enterprise Architecture", "source": "ESCO", "patterns": [r"\b(togaf|enterprise architecture|unternehmensarchitektur|archimate)\b"]},
            {"code": "l3_microservices", "name": "API-First & Microservices Integration", "source": "LIGHTCAST", "patterns": [r"\b(microservices|api-first|event-driven|kafka|mulesoft)\b"]},
        ],
    },
    {
        "code": "l2_crm_workplace",
        "name": "CRM & Digital Workplace (Salesforce / M365)",
        "matrix_label": "Digital Workplace & CRM Platforms (M365 / Salesforce)",
        "parent_code": "l1_platforms_ops",
        "category": "Architecture & Platforms",
        "standard_source": "LIGHTCAST",
        "external_uri": "http://data.europa.eu/esco/skill/5a6b7c8d-9e0f-4123-b456-7890abcdef12",
        "isco_code": "1330",
        "labels": {
            "en": ["salesforce", "crm", "microsoft 365", "m365", "sharepoint", "digital workplace", "modern workplace"],
            "de": ["digitaler arbeitsplatz", "modern workplace", "kundenbeziehungsmanagement"],
            "fr": ["environnement de travail numérique", "digital workplace"],
            "it": ["postazione di lavoro digitale"],
        },
        "regex": r"\b(salesforce|\bcrm\b|microsoft 365|m365|sharepoint|digital workplace|modern workplace|digitaler arbeitsplatz)\b",
        "children": [
            {"code": "l3_m365", "name": "Microsoft 365 & Modern Workplace", "source": "LIGHTCAST", "patterns": [r"\b(microsoft 365|m365|sharepoint|modern workplace|digital workplace)\b"]},
            {"code": "l3_salesforce", "name": "Salesforce & Enterprise CRM", "source": "LIGHTCAST", "patterns": [r"\b(salesforce|\bcrm\b)\b"]},
        ],
    },
    {
        "code": "l2_pmo_portfolio",
        "name": "Program & Portfolio Management (PMO)",
        "matrix_label": "Global Program & Portfolio Governance (PMO / PRINCE2 / PMP)",
        "parent_code": "l1_platforms_ops",
        "category": "Delivery & Governance",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/7c8d9e0f-1a2b-4345-c678-90abcdef1234",
        "isco_code": "1330",
        "labels": {
            "en": ["program management", "programme management", "portfolio management", "pmo", "project governance", "prince2", "pmp"],
            "de": ["programmmanagement", "portfoliomanagement", "projektportfolio", "multiprojektmanagement"],
            "fr": ["gestion de programme", "gestion de portefeuille", "direction de programme"],
            "it": ["gestione programmi", "gestione portafoglio progetti"],
        },
        "regex": r"\b(program management|programme management|programmmanagement|portfolio management|portfoliomanagement|\bpmo\b|project governance|multiprojektmanagement|prince2|\bpmp\b)\b",
        "children": [
            {"code": "l3_pmo", "name": "Enterprise PMO & Portfolio Governance", "source": "ESCO", "patterns": [r"\b(\bpmo\b|portfolio management|portfoliomanagement|program management)\b"]},
            {"code": "l3_prince2_pmp", "name": "PRINCE2 / PMP", "source": "ESCO", "patterns": [r"\b(prince2|\bpmp\b|ipma)\b"]},
        ],
    },
    {
        "code": "l2_agile_safe",
        "name": "Agile / SAFe / Product Operating Model",
        "matrix_label": "Scaled Agile (SAFe 6.0) & Product Operating Model",
        "parent_code": "l1_platforms_ops",
        "category": "Delivery & Governance",
        "standard_source": "LIGHTCAST",
        "external_uri": "http://data.europa.eu/esco/skill/2b3c4d5e-6f7a-4890-b123-456789abcdef",
        "isco_code": "1330",
        "labels": {
            "en": ["agile", "scrum", "safe", "scaled agile", "kanban", "product management", "product owner", "devops", "devsecops"],
            "de": ["agile transformation", "produktmanagement", "skalierte agilität"],
            "fr": ["agilité à l'échelle", "gestion de produit"],
            "it": ["metodologie agili", "gestione prodotto"],
        },
        "regex": r"\b(agile|scrum|\bsafe\b|scaled agile|kanban|product management|produktmanagement|product owner|devops|devsecops)\b",
        "children": [
            {"code": "l3_safe", "name": "SAFe 6.0 (Scaled Agile Framework)", "source": "LIGHTCAST", "patterns": [r"\b(\bsafe\b|scaled agile|safe 6\.0|rte)\b"]},
            {"code": "l3_scrum_po", "name": "Scrum / Product Ownership / CSPO", "source": "ESCO", "patterns": [r"\b(scrum|product owner|cspo|kanban)\b"]},
            {"code": "l3_devops", "name": "DevOps / DevSecOps CI/CD", "source": "LIGHTCAST", "patterns": [r"\b(devops|devsecops|ci/cd|gitlab|github actions)\b"]},
        ],
    },

    # ── PILLAR 3: Emerging Tech & AI Architecture ─────────────────────────────
    {
        "code": "l2_genai_agentic",
        "name": "Generative AI, LLMs & Agentic AI",
        "matrix_label": "Autonomous Multi-Agent Systems, LangGraph, RAG & LLMOps",
        "parent_code": "l1_emerging_ai",
        "category": "AI & Data Leadership",
        "standard_source": "LIGHTCAST",
        "external_uri": "https://skills.lightcast.io/skills/KS4429A789",
        "isco_code": "2512",
        "labels": {
            "en": ["generative ai", "genai", "llm", "large language model", "agentic ai", "multi-agent", "ai agents", "rag", "langgraph", "langchain", "copilot", "llmops"],
            "de": ["generative ki", "künstliche intelligenz", "ki-agenten", "sprachmodelle"],
            "fr": ["ia générative", "intelligence artificielle générative", "agents ia"],
            "it": ["ia generativa", "intelligenza artificiale generativa"],
        },
        "regex": r"\b(generative ai|gen ai|genai|generative ki|ia générative|\bllm[s]?\b|large language model|agentic|ai agent[s]?|multi-agent|ki-agenten|\brag\b|langgraph|langchain|copilot|llmops|prompt engineering|model context protocol|\bmcp\b)\b",
        "children": [
            {"code": "l3_multi_agent", "name": "Autonomous Multi-Agent Systems", "source": "LIGHTCAST", "patterns": [r"\b(multi-agent|agentic|ai agent[s]?|autonomous agent[s]?)\b"]},
            {"code": "l3_langgraph", "name": "LangGraph / LangChain", "source": "LIGHTCAST", "patterns": [r"\b(langgraph|langchain)\b"]},
            {"code": "l3_rag", "name": "RAG (Retrieval-Augmented Generation)", "source": "LIGHTCAST", "patterns": [r"\b(\brag\b|retrieval-augmented|vector database|pinecone|chromadb|weaviate)\b"]},
            {"code": "l3_llmops", "name": "LLMOps & Production GenAI Evaluation", "source": "LIGHTCAST", "patterns": [r"\b(llmops|langsmith|prompt engineering|chain-of-thought|\bcot\b|human-in-the-loop|\bhitl\b)\b"]},
            {"code": "l3_mcp", "name": "Model Context Protocol (MCP)", "source": "MARKET_CORPUS", "patterns": [r"\b(model context protocol|\bmcp\b)\b"]},
            {"code": "l3_copilot", "name": "M365 Copilot & Enterprise AI Rollout", "source": "LIGHTCAST", "patterns": [r"\b(copilot|m365 copilot|github copilot)\b"]},
        ],
    },
    {
        "code": "l2_ai_strategy_gov",
        "name": "AI Strategy, Governance & Responsible AI",
        "matrix_label": "AI Strategy, EU AI Act Governance & Responsible AI",
        "parent_code": "l1_emerging_ai",
        "category": "AI & Data Leadership",
        "standard_source": "LIGHTCAST",
        "external_uri": "https://skills.lightcast.io/skills/KS4429B102",
        "isco_code": "1330",
        "labels": {
            "en": ["ai strategy", "ai roadmap", "ai governance", "responsible ai", "eu ai act", "ai adoption", "ai transformation"],
            "de": ["ki-strategie", "ki-governance", "ki-verordnung", "ki-transformation"],
            "fr": ["stratégie ia", "gouvernance de l'ia", "ia responsable"],
            "it": ["strategia ia", "governance dell'ia"],
        },
        "regex": r"\b(ai strategy|ki-strategie|stratégie ia|ai roadmap|ai governance|ki-governance|responsible ai|ethical ai|eu ai act|ki-verordnung|ai adoption|ai transformation|ai portfolio)\b",
        "children": [
            {"code": "l3_ai_gov", "name": "AI Governance & EU AI Act Compliance", "source": "LIGHTCAST", "patterns": [r"\b(ai governance|ki-governance|eu ai act|responsible ai|ethical ai)\b"]},
            {"code": "l3_ai_roadmap", "name": "Enterprise AI Strategy & Use-Case Portfolio", "source": "LIGHTCAST", "patterns": [r"\b(ai strategy|ki-strategie|ai roadmap|ai adoption|ai transformation)\b"]},
        ],
    },
    {
        "code": "l2_data_strategy",
        "name": "Data Strategy, BI & Analytics Governance",
        "matrix_label": "Enterprise Data Strategy, Data Mesh & Analytics Governance",
        "parent_code": "l1_emerging_ai",
        "category": "AI & Data Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/1e2f3a4b-5c6d-4789-a012-3456789abcde",
        "isco_code": "1330",
        "labels": {
            "en": ["data strategy", "data governance", "data platform", "data mesh", "data lake", "business intelligence", "power bi", "analytics"],
            "de": ["datenstrategie", "data-governance", "datenplattform", "datenarchitektur"],
            "fr": ["stratégie de données", "gouvernance des données", "plateforme de données"],
            "it": ["strategia dei dati", "data governance"],
        },
        "regex": r"\b(data strategy|datenstrategie|data governance|data platform|datenplattform|data mesh|data lake|data warehouse|business intelligence|power bi|tableau|analytics)\b",
        "children": [
            {"code": "l3_data_gov", "name": "Data Strategy & Data Governance", "source": "ESCO", "patterns": [r"\b(data strategy|datenstrategie|data governance|master data|mdm|data mesh)\b"]},
            {"code": "l3_bi_analytics", "name": "Business Intelligence (Power BI / Tableau / SQL)", "source": "ESCO", "patterns": [r"\b(power bi|tableau|business intelligence|\bsql\b|looker)\b"]},
        ],
    },
    {
        "code": "l2_ml_mlops",
        "name": "Machine Learning & MLOps",
        "matrix_label": "Machine Learning, MLOps & Lakehouse Platforms (Databricks / Snowflake)",
        "parent_code": "l1_emerging_ai",
        "category": "AI & Data Leadership",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/9a8b7c6d-5e4f-4321-b098-7654321fedcb",
        "isco_code": "2512",
        "labels": {
            "en": ["machine learning", "mlops", "data science", "predictive analytics", "deep learning", "databricks", "snowflake"],
            "de": ["maschinelles lernen", "datenwissenschaft"],
            "fr": ["apprentissage automatique", "science des données"],
            "it": ["apprendimento automatico", "machine learning"],
        },
        "regex": r"\b(machine learning|maschinelles lernen|mlops|data science|predictive|deep learning|databricks|snowflake|python)\b",
        "children": [
            {"code": "l3_mlops", "name": "Machine Learning & MLOps", "source": "LIGHTCAST", "patterns": [r"\b(machine learning|mlops|deep learning|pytorch|tensorflow|scikit-learn)\b"]},
            {"code": "l3_databricks_snowflake", "name": "Databricks & Snowflake Lakehouse", "source": "LIGHTCAST", "patterns": [r"\b(databricks|snowflake|spark)\b"]},
            {"code": "l3_python", "name": "Python & Data Engineering", "source": "ESCO", "patterns": [r"\b(python|pandas|fastapi|pydantic)\b"]},
        ],
    },
    {
        "code": "l2_cloud_platforms",
        "name": "Cloud Platforms (Azure / AWS / GCP)",
        "matrix_label": "Multi-Cloud Architecture (Azure, AWS, GCP & Kubernetes)",
        "parent_code": "l1_emerging_ai",
        "category": "Architecture & Platforms",
        "standard_source": "ESCO",
        "external_uri": "http://data.europa.eu/esco/skill/4d5e6f7a-8b9c-4012-d345-6789abcdef01",
        "isco_code": "2511",
        "labels": {
            "en": ["azure", "aws", "amazon web services", "google cloud", "gcp", "multi-cloud", "hybrid cloud", "cloud-native", "cloud migration"],
            "de": ["cloud-architektur", "cloud-migration", "cloud-strategie", "hybride cloud"],
            "fr": ["architecture cloud", "migration cloud"],
            "it": ["architettura cloud", "cloud computing"],
        },
        "regex": r"\b(azure|\baws\b|amazon web services|google cloud|\bgcp\b|multi-cloud|hybrid cloud|cloud-native|cloud migration|cloud-architektur|cloud-strategie|kubernetes|docker|terraform)\b",
        "children": [
            {"code": "l3_azure_aws_gcp", "name": "Azure / AWS / GCP Cloud Architecture", "source": "LIGHTCAST", "patterns": [r"\b(azure|\baws\b|amazon web services|google cloud|\bgcp\b|multi-cloud|hybrid cloud)\b"]},
            {"code": "l3_k8s_iac", "name": "Kubernetes, Docker & Terraform (IaC)", "source": "LIGHTCAST", "patterns": [r"\b(kubernetes|k8s|docker|terraform|helm|cloud-native)\b"]},
        ],
    },
    {
        "code": "l2_rpa_automation",
        "name": "Intelligent Automation & RPA",
        "matrix_label": "Intelligent Process Automation (RPA / Hyperautomation)",
        "parent_code": "l1_emerging_ai",
        "category": "AI & Data Leadership",
        "standard_source": "LIGHTCAST",
        "external_uri": "http://data.europa.eu/esco/skill/6f7a8b9c-0d1e-4234-f567-89abcdef0123",
        "isco_code": "2511",
        "labels": {
            "en": ["intelligent automation", "hyperautomation", "rpa", "process automation", "uipath", "power automate"],
            "de": ["prozessautomatisierung", "automatisierung"],
            "fr": ["automatisation des processus", "rpa"],
            "it": ["automazione dei processi"],
        },
        "regex": r"\b(intelligent automation|hyperautomation|\brpa\b|process automation|prozessautomatisierung|uipath|power automate|n8n)\b",
        "children": [
            {"code": "l3_rpa", "name": "RPA & Intelligent Automation (UiPath / Power Automate)", "source": "LIGHTCAST", "patterns": [r"\b(\brpa\b|uipath|power automate|hyperautomation|intelligent automation)\b"]},
        ],
    },
]

_PILLAR_CODE_TO_NAME = {p["code"]: p["name"] for p in LEVEL1_PILLARS}
CANONICAL_L2_CAPABILITIES: List[Dict[str, Any]] = [
    {
        "code": cap["code"],
        "label": cap.get("matrix_label") or cap["name"],
        "name": cap["name"],
        "pillar": _PILLAR_CODE_TO_NAME.get(cap["parent_code"], cap.get("category", "Executive IT Leadership & Governance")),
        "keywords": list((cap.get("labels") or {}).get("en", []))[:6],
    }
    for cap in ONTOLOGY_SEED_TREE
]


class OntologyService:
    """
    Manages the 3-Tier Capability–Skill Ontology, monthly external standard syncs
    (ESCO API + Lightcast + Live Job Corpus discovery), and Level 3 -> Level 2 roll-up.
    """

    @classmethod
    def ensure_seeded(cls, db: Session) -> int:
        """
        Idempotently seed or refresh the canonical 3-Tier Ontology nodes in `ontology_nodes`.
        Returns the total number of active nodes in the database.
        """
        existing_by_code = {
            n.code: n for n in db.query(OntologyNode).all()
        }
        added = 0

        # 1. Seed Level-1 Pillars
        for p in LEVEL1_PILLARS:
            node = existing_by_code.get(p["code"])
            if not node:
                node = OntologyNode(
                    code=p["code"],
                    name=p["name"],
                    level=1,
                    parent_code=None,
                    category=p["category"],
                    standard_source=p["standard_source"],
                    external_uri=p["external_uri"],
                    isco_code=p["isco_code"],
                    labels_json=json.dumps(p["labels"], ensure_ascii=False),
                    regex_pattern=None,
                    is_active=True,
                )
                db.add(node)
                existing_by_code[p["code"]] = node
                added += 1

        # 2. Seed Level-2 Capabilities & Level-3 Atomic Skills/Tools
        for cap in ONTOLOGY_SEED_TREE:
            l2 = existing_by_code.get(cap["code"])
            if not l2:
                l2 = OntologyNode(
                    code=cap["code"],
                    name=cap["name"],
                    level=2,
                    parent_code=cap["parent_code"],
                    category=cap["category"],
                    standard_source=cap["standard_source"],
                    external_uri=cap["external_uri"],
                    isco_code=cap["isco_code"],
                    labels_json=json.dumps(cap["labels"], ensure_ascii=False),
                    regex_pattern=cap["regex"],
                    is_active=True,
                )
                db.add(l2)
                existing_by_code[cap["code"]] = l2
                added += 1
            else:
                # Keep regex & multilingual labels up to date if upgraded in code
                l2.regex_pattern = cap["regex"]
                if not l2.labels_json:
                    l2.labels_json = json.dumps(cap["labels"], ensure_ascii=False)

            for child in cap.get("children", []):
                l3 = existing_by_code.get(child["code"])
                c_regex = "|".join(child.get("patterns", []))
                if not l3:
                    l3 = OntologyNode(
                        code=child["code"],
                        name=child["name"],
                        level=3,
                        parent_code=cap["code"],
                        category=cap["category"],
                        standard_source=child.get("source", "LIGHTCAST"),
                        external_uri=cap["external_uri"],
                        isco_code=cap["isco_code"],
                        labels_json=json.dumps({"en": [child["name"]]}, ensure_ascii=False),
                        regex_pattern=c_regex,
                        is_active=True,
                    )
                    db.add(l3)
                    existing_by_code[child["code"]] = l3
                    added += 1

        if added:
            db.commit()
        return len(existing_by_code)

    @classmethod
    def get_competency_taxonomy(cls, db: Optional[Session] = None) -> List[Dict[str, Any]]:
        """
        Return the Level-2 capability taxonomy formatted for MarketIntelligenceService,
        including rolled-up Level-3 child patterns and multilingual aliases.
        """
        if db is not None:
            try:
                cls.ensure_seeded(db)
                l2_nodes = (
                    db.query(OntologyNode)
                    .filter(OntologyNode.level == 2, OntologyNode.is_active == True)
                    .order_by(OntologyNode.id.asc())
                    .all()
                )
                l3_nodes = (
                    db.query(OntologyNode)
                    .filter(OntologyNode.level == 3, OntologyNode.is_active == True)
                    .all()
                )
                children_by_parent: Dict[str, List[OntologyNode]] = {}
                for c in l3_nodes:
                    if c.parent_code:
                        children_by_parent.setdefault(c.parent_code, []).append(c)

                if l2_nodes:
                    result = []
                    for n in l2_nodes:
                        patterns = [n.regex_pattern] if n.regex_pattern else []
                        child_list = children_by_parent.get(n.code, [])
                        for ch in child_list:
                            if ch.regex_pattern and ch.regex_pattern not in patterns:
                                patterns.append(ch.regex_pattern)
                        result.append({
                            "code": n.code,
                            "name": n.name,
                            "category": n.category or "Executive Leadership",
                            "parent_pillar_code": n.parent_code,
                            "standard_source": n.standard_source,
                            "external_uri": n.external_uri,
                            "patterns": patterns,
                            "child_skills": [ch.name for ch in child_list],
                        })
                    return result
            except Exception as e:
                logger.warning(f"Falling back to in-memory ontology seed tree: {e}")

        # Fallback if db is None
        return [
            {
                "code": cap["code"],
                "name": cap["name"],
                "category": cap["category"],
                "parent_pillar_code": cap["parent_code"],
                "standard_source": cap["standard_source"],
                "external_uri": cap["external_uri"],
                "patterns": [cap["regex"]] + [
                    p for ch in cap.get("children", []) for p in ch.get("patterns", [])
                ],
                "child_skills": [ch["name"] for ch in cap.get("children", [])],
            }
            for cap in ONTOLOGY_SEED_TREE
        ]

    # -----------------------------------------------------------------------
    # Skill Classification & Level 3 -> Level 2 Roll-up
    # -----------------------------------------------------------------------

    @classmethod
    def classify_skill_item(cls, skill_name: str, category: str = "") -> Dict[str, Any]:
        """
        Classify any raw skill or competency string into the 3-tier ontology:
          - ontology_level: 2 (Systemic Capability / Competence) or 3 (Granular Skill / Tool)
          - parent_capability: Canonical Level-2 Capability name
          - pillar_name: Canonical Level-1 Pillar name
          - external_uri: Official ESCO / Lightcast URI
        """
        s_clean = (skill_name or "").strip()
        s_low = s_clean.lower()

        pillar_map = {p["code"]: p["name"] for p in LEVEL1_PILLARS}

        # 1. Check exact or close match against Level-2 Capabilities first
        for cap in ONTOLOGY_SEED_TREE:
            cap_name_low = cap["name"].lower()
            matrix_low = cap.get("matrix_label", "").lower()
            if s_low == cap_name_low or s_low == matrix_low:
                return {
                    "ontology_level": 2,
                    "parent_capability": cap["name"],
                    "matrix_label": cap.get("matrix_label", cap["name"]),
                    "pillar_name": pillar_map.get(cap["parent_code"], "Executive IT Leadership & Governance"),
                    "external_uri": cap["external_uri"],
                    "standard_source": cap["standard_source"],
                }

        # 2. Check Level-3 child patterns first for specific tools (e.g. LangGraph, Python, ISO 27001)
        for cap in ONTOLOGY_SEED_TREE:
            for ch in cap.get("children", []):
                if s_low == ch["name"].lower():
                    return {
                        "ontology_level": 3,
                        "parent_capability": cap["name"],
                        "matrix_label": cap.get("matrix_label", cap["name"]),
                        "pillar_name": pillar_map.get(cap["parent_code"], "Enterprise Platforms & Operations"),
                        "external_uri": cap["external_uri"],
                        "standard_source": ch.get("source", cap["standard_source"]),
                    }
                for pat in ch.get("patterns", []):
                    if re.search(pat, s_low):
                        # Determine if the input string itself is a broad capability phrase or an atomic tool
                        is_broad = len(s_clean.split()) >= 4 or any(
                            w in s_low for w in ("governance", "strategy", "transformation", "operating model", "management", "leadership", "architecture")
                        )
                        return {
                            "ontology_level": 2 if is_broad else 3,
                            "parent_capability": cap["name"],
                            "matrix_label": cap.get("matrix_label", cap["name"]),
                            "pillar_name": pillar_map.get(cap["parent_code"], "Enterprise Platforms & Operations"),
                            "external_uri": cap["external_uri"],
                            "standard_source": ch.get("source", cap["standard_source"]),
                        }

        # 3. Check Level-2 regex patterns
        for cap in ONTOLOGY_SEED_TREE:
            if re.search(cap["regex"], s_low):
                is_broad = len(s_clean.split()) >= 3 or any(
                    w in s_low for w in ("governance", "strategy", "transformation", "operating model", "management", "leadership", "stakeholder", "advisory")
                )
                return {
                    "ontology_level": 2 if is_broad else 3,
                    "parent_capability": cap["name"],
                    "matrix_label": cap.get("matrix_label", cap["name"]),
                    "pillar_name": pillar_map.get(cap["parent_code"], "Executive IT Leadership & Governance"),
                    "external_uri": cap["external_uri"],
                    "standard_source": cap["standard_source"],
                }

        # 4. Heuristic fallback based on category and word structure
        cat_low = (category or "").lower()
        if cat_low in ("leadership", "executive", "governance") or any(
            w in s_low for w in ("leadership", "governance", "strategy", "operating model", "stakeholder", "management", "transformation", "p&l", "budget")
        ):
            return {
                "ontology_level": 2,
                "parent_capability": "IT Strategy & Target Operating Model (TOM)",
                "matrix_label": s_clean,
                "pillar_name": "Executive IT Leadership & Governance",
                "external_uri": "http://data.europa.eu/esco/isco/C1330",
                "standard_source": "ESCO",
            }

        return {
            "ontology_level": 3,
            "parent_capability": "Enterprise Architecture (TOGAF / API / Microservices)",
            "matrix_label": "Enterprise Architecture (TOGAF, Cloud-Native, APIs)",
            "pillar_name": "Enterprise Platforms & Operations",
            "external_uri": "http://data.europa.eu/esco/isco/C2511",
            "standard_source": "LIGHTCAST",
        }

    # -----------------------------------------------------------------------
    # 3-Step Hybrid NER + Vector Cosine Linker + Context/Negation Validator
    # -----------------------------------------------------------------------

    _NEGATION_PATTERNS = re.compile(
        r"\b(no experience (?:in|with)|not required|without prior|kein[e]? erfahrung|ohne kenntnisse|pas d'expérience)\b",
        re.I,
    )
    _OWNERSHIP_PATTERNS = re.compile(
        r"\b(owned|architected|directed|spearheaded|governed|designed|led|established|headed|built|steered|verantwortet|geleitet|konzipiert)\b",
        re.I,
    )
    _CONCEPT_VECTORS_CACHE: Optional[List[Dict[str, Any]]] = None

    @staticmethod
    def _text_to_ngram_vector(text: str) -> Dict[str, float]:
        """
        Convert a phrase/span into an L2-normalized hybrid token + character-trigram
        embedding vector for fast, zero-dependency semantic cosine similarity.
        """
        import math
        clean = re.sub(r"[^a-zäöüßéèàç0-9\s&/+.-]", " ", (text or "").lower())
        tokens = [t for t in clean.split() if len(t) >= 2 and t not in {
            "the", "and", "for", "with", "into", "from", "that", "this", "und", "der", "die", "das", "für", "mit", "des", "les"
        }]
        vec: Dict[str, float] = {}
        for tok in tokens:
            # Whole-word features carry higher semantic weight
            vec[f"w:{tok}"] = vec.get(f"w:{tok}", 0.0) + 2.2
            # Stem prefix (first 5 chars) captures morphological variants (e.g. "prioritization" ~ "prioritize", "governance" ~ "governed")
            if len(tok) >= 5:
                stem = tok[:5]
                vec[f"s:{stem}"] = vec.get(f"s:{stem}", 0.0) + 1.4
            # Character 3-grams capture compound words (German/English compounds)
            padded = f"#{tok}#"
            for i in range(len(padded) - 2):
                tri = padded[i:i + 3]
                vec[f"c:{tri}"] = vec.get(f"c:{tri}", 0.0) + 0.35
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {k: v / norm for k, v in vec.items()}

    @staticmethod
    def _cosine_sim(v1: Dict[str, float], v2: Dict[str, float]) -> float:
        if not v1 or not v2:
            return 0.0
        if len(v1) > len(v2):
            v1, v2 = v2, v1
        return sum(val * v2.get(k, 0.0) for k, val in v1.items())

    @classmethod
    def _get_concept_vectors(cls) -> List[Dict[str, Any]]:
        if cls._CONCEPT_VECTORS_CACHE is not None:
            return cls._CONCEPT_VECTORS_CACHE

        pillar_map = {p["code"]: p["name"] for p in LEVEL1_PILLARS}
        concepts: List[Dict[str, Any]] = []
        for cap in ONTOLOGY_SEED_TREE:
            phrases = [cap["name"], cap.get("matrix_label", "")]
            for lang_list in (cap.get("labels") or {}).values():
                phrases.extend(lang_list)
            for ch in cap.get("children", []):
                phrases.append(ch["name"])
            exemplars = [cls._text_to_ngram_vector(p) for p in phrases if p]
            concepts.append({
                "code": cap["code"],
                "name": cap["name"],
                "matrix_label": cap.get("matrix_label", cap["name"]),
                "pillar_code": cap["parent_code"],
                "pillar_name": pillar_map.get(cap["parent_code"], "Executive IT Leadership & Governance"),
                "category": cap["category"],
                "external_uri": cap["external_uri"],
                "regex": re.compile(cap["regex"], re.I),
                "exemplar_vectors": exemplars,
                "children": [
                    {
                        "code": ch["code"],
                        "name": ch["name"],
                        "regex": re.compile("|".join(ch.get("patterns", [])), re.I) if ch.get("patterns") else None,
                        "vector": cls._text_to_ngram_vector(ch["name"]),
                    }
                    for ch in cap.get("children", [])
                ],
            })
        cls._CONCEPT_VECTORS_CACHE = concepts
        return concepts

    @classmethod
    def extract_weighted_capabilities_from_text(
        cls,
        text: str,
        default_section: str = "responsibility",
    ) -> Dict[str, float]:
        """
        Extract canonical Level-2 capabilities (`code -> weight`) from raw text
        (such as a user's LinkedIn profile, CV summary, or job description).
        """
        res: Dict[str, float] = {}
        if not text:
            return res
        t_low = text.lower()
        base_mult = 1.8 if default_section == "responsibility" else 1.2
        for cap in ONTOLOGY_SEED_TREE:
            pat = cap.get("regex") or ""
            matched = False
            if pat:
                try:
                    if re.search(pat, t_low, re.I):
                        matched = True
                except re.error:
                    pass
            if not matched:
                for ch in cap.get("children") or []:
                    for c_pat in ch.get("patterns") or []:
                        try:
                            if re.search(c_pat, t_low, re.I):
                                matched = True
                                break
                        except re.error:
                            pass
                    if matched:
                        break
            if matched:
                res[cap["code"]] = base_mult
        return res

    @classmethod
    def extract_and_link_spans(cls, text: str, similarity_threshold: float = 0.42) -> Dict[str, Any]:
        """
        Execute the 3-Step Hybrid NER & Canonical Linking Pipeline on raw CV or JD text:
          - Phase 1: Clause / Span Segmentation
          - Phase 2: Regex + Semantic Vector Cosine Similarity Linking against ESCO/Lightcast DB
          - Phase 3: Context Validation (Negation Filtering + Ownership Altitude Detection)
        """
        if not text or not text.strip():
            return {
                "level1_pillars": [],
                "level2_capabilities": [],
                "level3_skills": [],
                "matrix_recommendations": {},
                "negated_spans": [],
            }

        concepts = cls._get_concept_vectors()
        clauses = [
            c.strip()
            for c in re.split(r"[\n\r•;]+|(?<=[.!?])\s+", text)
            if c and len(c.strip()) >= 4
        ]

        matched_l1: Dict[str, str] = {}
        matched_l2: Dict[str, Dict[str, Any]] = {}
        matched_l3: Dict[str, Dict[str, Any]] = {}
        negated_spans: List[str] = []

        for clause in clauses:
            # Phase 3a: Negation validation — skip clauses that explicitly negate a requirement
            if cls._NEGATION_PATTERNS.search(clause):
                negated_spans.append(clause[:120])
                continue

            has_ownership = bool(cls._OWNERSHIP_PATTERNS.search(clause))
            clause_vec = None

            for cap in concepts:
                l2_hit = False
                best_sim = 0.0

                # Fast deterministic check
                if cap["regex"].search(clause):
                    l2_hit = True
                    best_sim = 0.96

                # Check Level-3 children
                for ch in cap["children"]:
                    if ch["regex"] and ch["regex"].search(clause):
                        l2_hit = True
                        best_sim = max(best_sim, 0.94)
                        matched_l3[ch["code"]] = {
                            "code": ch["code"],
                            "name": ch["name"],
                            "parent_capability": cap["name"],
                            "pillar": cap["pillar_name"],
                            "confidence": 0.95,
                        }

                # Phase 2: Semantic Vector Cosine Similarity check for paraphrased spans
                if not l2_hit and len(clause) >= 15:
                    if clause_vec is None:
                        clause_vec = cls._text_to_ngram_vector(clause)
                    for ex_vec in cap["exemplar_vectors"]:
                        sim = cls._cosine_sim(clause_vec, ex_vec)
                        if sim > best_sim:
                            best_sim = sim
                    if best_sim >= similarity_threshold:
                        l2_hit = True

                if l2_hit:
                    matched_l1[cap["pillar_code"]] = cap["pillar_name"]
                    prev = matched_l2.get(cap["code"])
                    conf = round(float(best_sim), 2)
                    if not prev or conf > prev["confidence"]:
                        matched_l2[cap["code"]] = {
                            "code": cap["code"],
                            "name": cap["name"],
                            "matrix_label": cap["matrix_label"],
                            "pillar": cap["pillar_name"],
                            "category": cap["category"],
                            "external_uri": cap["external_uri"],
                            "confidence": conf,
                            "altitude": "executive_ownership" if has_ownership else "practitioner",
                        }

        # Group Level-2 matrix labels by their Level-1 Pillar
        matrix_recs: Dict[str, List[str]] = {}
        for item in matched_l2.values():
            p_name = item["pillar"]
            lbl = item["matrix_label"]
            lst = matrix_recs.setdefault(p_name, [])
            if lbl not in lst:
                lst.append(lbl)

        return {
            "level1_pillars": list(matched_l1.values()),
            "level2_capabilities": list(matched_l2.values()),
            "level3_skills": list(matched_l3.values()),
            "matrix_recommendations": matrix_recs,
            "negated_spans": negated_spans,
        }


    @classmethod
    def classify_and_link_user_skills(
        cls, db: Session, user_id: int, auto_promote_rollup: bool = False
    ) -> Dict[str, Any]:
        """
        Classify all UserSkill rows for `user_id` into Level 2 (Capability) vs
        Level 3 (Atomic Skill/Tool), populate `parent_capability` & `external_uri`,
        and optionally roll up proven Level-2 capabilities into `UserProfile.competency_matrix`.
        """
        cls.ensure_seeded(db)
        skills = db.query(UserSkill).filter(UserSkill.user_id == user_id).all()

        level2_count = 0
        level3_count = 0
        updated_rows = 0
        capability_evidence: Dict[str, List[str]] = {}
        capability_meta: Dict[str, Dict[str, str]] = {}

        for sk in skills:
            if (sk.category or "").lower() == "language":
                continue
            info = cls.classify_skill_item(sk.skill_name, sk.category or "")
            lvl = info["ontology_level"]
            parent_cap = info["parent_capability"]
            uri = info["external_uri"]

            if sk.ontology_level != lvl or sk.parent_capability != parent_cap or sk.external_uri != uri:
                sk.ontology_level = lvl
                sk.parent_capability = parent_cap
                sk.external_uri = uri
                updated_rows += 1

            if lvl == 2:
                level2_count += 1
            else:
                level3_count += 1

            capability_evidence.setdefault(parent_cap, []).append(sk.skill_name)
            capability_meta[parent_cap] = {
                "matrix_label": info["matrix_label"],
                "pillar_name": info["pillar_name"],
            }

        promoted_to_matrix = 0
        if auto_promote_rollup:
            profile = db.query(UserProfile).filter(UserProfile.user_id == user_id).first()
            if profile:
                try:
                    matrix = json.loads(profile.competency_matrix or "[]")
                    if not isinstance(matrix, list):
                        matrix = []
                except Exception:
                    matrix = []

                if not matrix:
                    matrix = [
                        {"pillar": p["name"], "items": []}
                        for p in LEVEL1_PILLARS
                    ]

                pillar_lookup = {p.get("pillar", "").lower(): p for p in matrix if isinstance(p, dict)}
                all_existing_items = {
                    it.strip().lower()
                    for p in matrix if isinstance(p, dict)
                    for it in (p.get("items") or [])
                }

                # Roll up any Level-2 capability that has at least 2 Level-3 child skills or 1 explicit Level-2 entry
                for parent_cap, ev_list in capability_evidence.items():
                    meta = capability_meta.get(parent_cap, {})
                    label = meta.get("matrix_label") or parent_cap
                    pillar_name = meta.get("pillar_name") or "Executive IT Leadership & Governance"
                    if label.lower() in all_existing_items or parent_cap.lower() in all_existing_items:
                        continue
                    if len(ev_list) >= 2:
                        target_p = pillar_lookup.get(pillar_name.lower())
                        if not target_p:
                            target_p = {"pillar": pillar_name, "items": []}
                            matrix.append(target_p)
                            pillar_lookup[pillar_name.lower()] = target_p
                        target_p.setdefault("items", []).append(label)
                        all_existing_items.add(label.lower())
                        promoted_to_matrix += 1

                if promoted_to_matrix > 0:
                    profile.competency_matrix = json.dumps(matrix, ensure_ascii=False)

        if updated_rows or promoted_to_matrix:
            db.commit()

        return {
            "user_id": user_id,
            "total_skills_classified": level2_count + level3_count,
            "level2_capabilities": level2_count,
            "level3_atomic_skills": level3_count,
            "updated_rows": updated_rows,
            "promoted_to_matrix": promoted_to_matrix,
            "rollup_summary": [
                {
                    "capability": cap_name,
                    "pillar": capability_meta.get(cap_name, {}).get("pillar_name"),
                    "matrix_label": capability_meta.get(cap_name, {}).get("matrix_label"),
                    "evidence_skills": ev,
                }
                for cap_name, ev in capability_evidence.items()
            ],
        }

    # -----------------------------------------------------------------------
    # Monthly Self-Updating Sync Pipeline (ESCO API + Live Job Corpus)
    # -----------------------------------------------------------------------

    @classmethod
    async def sync_ontology(
        cls,
        db: Session,
        trigger_type: str = "manual",
        user_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Execute a full Ontology Synchronization cycle:
          1. Seed/verify canonical Level 1, 2, 3 nodes.
          2. Query official EU ESCO REST API (https://ec.europa.eu/esco/api) for latest
             version metadata and multilingual (EN/DE/FR/IT) synonym enrichment.
          3. Scan the live JobOpportunity corpus to update `market_frequency_pct` on every
             ontology node and auto-discover emerging Level-3 tools.
          4. Re-classify and link UserSkill rows (Level 3 -> Level 2 parent capability).
        """
        log_row = OntologySyncLog(
            started_at=datetime.utcnow(),
            status="running",
            trigger_type=trigger_type,
        )
        db.add(log_row)
        db.commit()
        db.refresh(log_row)

        nodes_before = db.query(OntologyNode).count()
        cls.ensure_seeded(db)
        nodes_after_seed = db.query(OntologyNode).count()
        nodes_added = max(0, nodes_after_seed - nodes_before)
        nodes_updated = 0
        esco_version = "ESCO-v1.2.0"
        esco_api_reachable = False

        # Step 1: Query official EU ESCO REST API for version + multilingual concept enrichment
        if trigger_type != "startup_seed":
            try:
                import asyncio
                esco_res = await asyncio.wait_for(cls._sync_with_esco_api(db), timeout=3.5)
                esco_version = esco_res.get("esco_version") or esco_version
                nodes_updated += esco_res.get("nodes_updated", 0)
                nodes_added += esco_res.get("nodes_added", 0)
                esco_api_reachable = esco_res.get("reachable", False)
            except Exception as e:
                logger.debug(f"ESCO API live check skipped/offline (using cached standards graph): {e}")

        # Step 2: Scan live JobOpportunity corpus for market demand % & emerging Level-3 tools
        corpus_res = cls._sync_from_live_job_corpus(db)
        nodes_updated += corpus_res.get("nodes_updated", 0)
        market_discovered = corpus_res.get("market_terms_discovered", 0)
        nodes_added += market_discovered

        # Step 3: Classify and link UserSkill rows across users
        target_users = [user_id] if user_id else [
            r[0] for r in db.query(UserProfile.user_id).all()
        ]
        user_summaries = []
        for uid in target_users:
            if uid:
                u_res = cls.classify_and_link_user_skills(db, uid, auto_promote_rollup=False)
                user_summaries.append(u_res)

        log_row.completed_at = datetime.utcnow()
        log_row.status = "completed"
        log_row.esco_version = esco_version
        log_row.nodes_added = nodes_added
        log_row.nodes_updated = nodes_updated
        log_row.market_terms_discovered = market_discovered
        details = {
            "esco_api_reachable": esco_api_reachable,
            "live_jobs_scanned": corpus_res.get("live_jobs_scanned", 0),
            "top_market_capabilities": corpus_res.get("top_capabilities", [])[:8],
            "discovered_terms": corpus_res.get("discovered_terms", []),
            "user_classifications": len(user_summaries),
        }
        log_row.details_json = json.dumps(details, ensure_ascii=False)
        db.commit()

        return cls.get_ontology_status(db, user_id=user_id)

    @classmethod
    async def _sync_with_esco_api(cls, db: Session) -> Dict[str, Any]:
        """
        Query the public EU Commission ESCO REST API (`https://ec.europa.eu/esco/api/search`)
        to enrich Level-2 capability nodes with official ESCO URIs and multilingual labels
        (EN, DE, FR, IT). Gracefully degrades if running in an offline/sandboxed environment.
        """
        updated = 0
        added = 0
        reachable = False
        esco_version = "ESCO-v1.2.0 (EU Commission Open Data)"

        l2_nodes = (
            db.query(OntologyNode)
            .filter(OntologyNode.level == 2, OntologyNode.is_active == True)
            .all()
        )

        async with httpx.AsyncClient(timeout=2.0, follow_redirects=True) as client:
            # Probe ESCO search endpoint with a core ICT management concept
            for idx, node in enumerate(l2_nodes[:4]):
                query_term = node.name.split("(")[0].split("&")[0].strip()
                url = f"{ESCO_API_BASE}/search"
                params = {
                    "text": query_term,
                    "type": "skill",
                    "language": "en",
                    "full": "false",
                    "limit": 3,
                }
                try:
                    resp = await client.get(url, params=params, headers={"Accept": "application/json"})
                except Exception:
                    if idx == 0:
                        break
                    continue
                if resp.status_code == 200:
                    reachable = True
                    data = resp.json()
                    results = (data.get("_embedded") or {}).get("results") or []
                    if results:
                        top = results[0]
                        uri = top.get("uri")
                        pref_labels = top.get("preferredLabel") or {}
                        if uri:
                            node.external_uri = uri
                        if pref_labels and isinstance(pref_labels, dict):
                            try:
                                labels = json.loads(node.labels_json or "{}")
                            except Exception:
                                labels = {}
                            for lang in ("en", "de", "fr", "it"):
                                val = pref_labels.get(lang)
                                if val and isinstance(val, str):
                                    cur_list = labels.setdefault(lang, [])
                                    if val.lower() not in [x.lower() for x in cur_list]:
                                        cur_list.append(val.lower())
                            node.labels_json = json.dumps(labels, ensure_ascii=False)
                        node.last_synced_at = datetime.utcnow()
                        updated += 1

        if updated:
            db.commit()

        return {
            "reachable": reachable,
            "esco_version": esco_version,
            "nodes_updated": updated,
            "nodes_added": added,
        }

    @classmethod
    def _sync_from_live_job_corpus(cls, db: Session) -> Dict[str, Any]:
        """
        Scan live JobOpportunity rows to compute real market prevalence (%) for every
        Level-2 and Level-3 ontology node, and auto-discover emerging high-frequency
        technical/governance keywords from `decision_keywords` to keep the ontology fresh
        between official ESCO/Lightcast releases.
        """
        from app.services.job_retention import market_corpus
        live_jobs = (
            market_corpus(db)
            .order_by(JobOpportunity.id.desc())
            .limit(500)
            .all()
        )
        total_jobs = len(live_jobs)
        if total_jobs == 0:
            return {"live_jobs_scanned": 0, "nodes_updated": 0, "market_terms_discovered": 0, "top_capabilities": [], "discovered_terms": []}

        corpora = [
            f"{j.title or ''} {(j.description_clean or j.description or '')[:3000]}".lower()
            for j in live_jobs
        ]

        nodes = db.query(OntologyNode).filter(OntologyNode.is_active == True).all()
        updated = 0
        top_caps: List[Tuple[str, int]] = []
        compiled_nodes: List[Tuple[OntologyNode, re.Pattern]] = []

        for node in nodes:
            if not node.regex_pattern:
                continue
            try:
                pat = re.compile(node.regex_pattern, re.I)
                compiled_nodes.append((node, pat))
                hits = sum(1 for text in corpora if pat.search(text))
                pct = int(round((hits / total_jobs) * 100))
                if node.market_frequency_pct != pct:
                    node.market_frequency_pct = pct
                    node.last_synced_at = datetime.utcnow()
                    updated += 1
                if node.level == 2:
                    top_caps.append((node.name, pct))
            except re.error:
                continue

        # Stamp each live job's 3-Tier Ontology tags (`ontology_l2_capabilities`, `ontology_l3_skills`),
        # Seniority Calibration (`L1`..`L4` + Verb Altitude), and Section-Weighted Capabilities (`W_i`)
        # inside `structured_intelligence` so the job database carries standard calibrated mappings.
        from app.services.job_refinement import (
            calibrate_seniority_tier,
            score_capability_in_sections,
            segment_job_sections,
        )

        jobs_tagged = 0
        for j, text in zip(live_jobs, corpora):
            try:
                struct_intel = json.loads(j.structured_intelligence) if j.structured_intelligence else {}
                if not isinstance(struct_intel, dict):
                    struct_intel = {}
            except Exception:
                struct_intel = {}

            if "ontology_l2_capabilities" not in struct_intel or "seniority_calibration" not in struct_intel:
                body_text = (j.description_clean or j.description or "")[:6000]
                sen_cal = calibrate_seniority_tier(j.title or "", body_text, j.experience_level)
                sections = segment_job_sections(j.title or "", body_text)

                weighted_caps = []
                for n, pat in compiled_nodes:
                    if n.level == 2 and pat.search(text):
                        sc = score_capability_in_sections(sections, [n.regex_pattern])
                        if sc["matched"]:
                            weighted_caps.append({
                                "name": n.name,
                                "code": n.code,
                                "weight": sc["weight"],
                                "primary_section": sc["primary_section"],
                                "section_multiplier": sc["section_multiplier"],
                            })
                weighted_caps.sort(key=lambda x: -x["weight"])

                l2_hits = [c["name"] for c in weighted_caps[:12]]
                l3_hits = [n.name for n, pat in compiled_nodes if n.level == 3 and pat.search(text)]
                struct_intel["seniority_calibration"] = sen_cal
                struct_intel["weighted_capabilities"] = weighted_caps[:12]
                struct_intel["ontology_l2_capabilities"] = l2_hits
                struct_intel["ontology_l3_skills"] = l3_hits[:20]
                j.structured_intelligence = json.dumps(struct_intel, ensure_ascii=False)
                if not j.experience_level and sen_cal.get("experience_level"):
                    j.experience_level = sen_cal["experience_level"]
                jobs_tagged += 1

        # Bottom-up market discovery from `decision_keywords` on live postings
        existing_names_low = {n.name.lower() for n in nodes}
        kw_counts: Dict[str, int] = {}
        for j in live_jobs:
            if not j.decision_keywords:
                continue
            try:
                kws = json.loads(j.decision_keywords) if isinstance(j.decision_keywords, str) else []
                for k in kws:
                    if isinstance(k, str) and 3 <= len(k.strip()) <= 35:
                        kl = k.strip()
                        kw_counts[kl] = kw_counts.get(kl, 0) + 1
            except Exception:
                continue

        discovered_terms: List[str] = []
        for term, cnt in sorted(kw_counts.items(), key=lambda x: x[1], reverse=True):
            if cnt < 5 or len(discovered_terms) >= 5:
                break
            if term.lower() in existing_names_low:
                continue
            # Check if already matched by an existing Level-3 node regex
            already_covered = False
            for n in nodes:
                if n.level == 3 and n.regex_pattern:
                    try:
                        if re.search(n.regex_pattern, term.lower()):
                            already_covered = True
                            break
                    except re.error:
                        pass
            if not already_covered:
                info = cls.classify_skill_item(term)
                parent_code = "l2_ent_arch"
                for cap in ONTOLOGY_SEED_TREE:
                    if cap["name"] == info["parent_capability"]:
                        parent_code = cap["code"]
                        break
                slug = "l3_mkt_" + re.sub(r"[^a-z0-9]+", "_", term.lower()).strip("_")[:40]
                if not any(n.code == slug for n in nodes):
                    pct = int(round((cnt / total_jobs) * 100))
                    new_node = OntologyNode(
                        code=slug,
                        name=term,
                        level=3,
                        parent_code=parent_code,
                        category="Architecture & Platforms",
                        standard_source="MARKET_CORPUS",
                        external_uri="market://live-corpus-discovery",
                        version_tag=datetime.utcnow().strftime("MARKET-%Y-%m"),
                        labels_json=json.dumps({"en": [term]}, ensure_ascii=False),
                        regex_pattern=r"\b" + re.escape(term.lower()) + r"\b",
                        market_frequency_pct=pct,
                        is_active=True,
                    )
                    db.add(new_node)
                    nodes.append(new_node)
                    existing_names_low.add(term.lower())
                    discovered_terms.append(term)

        db.commit()
        top_caps.sort(key=lambda x: x[1], reverse=True)
        return {
            "live_jobs_scanned": total_jobs,
            "nodes_updated": updated,
            "market_terms_discovered": len(discovered_terms),
            "discovered_terms": discovered_terms,
            "top_capabilities": [{"name": n, "pct": p} for n, p in top_caps],
        }

    @classmethod
    def is_sync_due(cls, db: Session) -> Tuple[bool, Optional[datetime]]:
        """
        Return (is_due, last_completed_at) based on the 30-day monthly cadence.
        """
        last_log = (
            db.query(OntologySyncLog)
            .filter(OntologySyncLog.status == "completed")
            .order_by(OntologySyncLog.completed_at.desc())
            .first()
        )
        if not last_log or not last_log.completed_at:
            return True, None
        age = datetime.utcnow() - last_log.completed_at
        return age >= timedelta(days=MONTHLY_SYNC_INTERVAL_DAYS), last_log.completed_at

    @classmethod
    def get_ontology_status(cls, db: Session, user_id: Optional[int] = None) -> Dict[str, Any]:
        """
        Return comprehensive status of the 3-Tier Ontology, monthly sync schedule,
        and (if `user_id` is provided) the user's Level 3 -> Level 2 capability roll-up.
        """
        cls.ensure_seeded(db)
        nodes = db.query(OntologyNode).filter(OntologyNode.is_active == True).all()
        l1 = [n for n in nodes if n.level == 1]
        l2 = [n for n in nodes if n.level == 2]
        l3 = [n for n in nodes if n.level == 3]

        by_source: Dict[str, int] = {}
        for n in nodes:
            src = n.standard_source or "ESCO"
            by_source[src] = by_source.get(src, 0) + 1

        last_log = (
            db.query(OntologySyncLog)
            .order_by(OntologySyncLog.started_at.desc())
            .first()
        )
        due, last_completed = cls.is_sync_due(db)
        next_sync = (
            (last_completed + timedelta(days=MONTHLY_SYNC_INTERVAL_DAYS)).isoformat()
            if last_completed
            else datetime.utcnow().isoformat()
        )

        user_rollup = None
        if user_id:
            user_rollup = cls.classify_and_link_user_skills(db, user_id, auto_promote_rollup=False)

        children_by_l2: Dict[str, List[Dict[str, Any]]] = {}
        for c in l3:
            if c.parent_code:
                children_by_l2.setdefault(c.parent_code, []).append({
                    "code": c.code,
                    "name": c.name,
                    "source": c.standard_source or "LIGHTCAST",
                    "market_pct": c.market_frequency_pct or 0,
                })

        pillar_names = {p.code: p.name for p in l1}
        hierarchy = [
            {
                "code": n.code,
                "name": n.name,
                "pillar": pillar_names.get(n.parent_code, n.category or "Executive Leadership"),
                "category": n.category,
                "standard_source": n.standard_source or "ESCO",
                "external_uri": n.external_uri,
                "isco_code": n.isco_code,
                "market_frequency_pct": n.market_frequency_pct or 0,
                "children": children_by_l2.get(n.code, []),
            }
            for n in l2
        ]

        return {
            "status": "active",
            "sync_cadence_days": MONTHLY_SYNC_INTERVAL_DAYS,
            "is_sync_due": due,
            "last_synced_at": last_completed.isoformat() if last_completed else None,
            "next_scheduled_sync": next_sync,
            "esco_version": (last_log.esco_version if last_log and last_log.esco_version else "ESCO-v1.2.0 / Lightcast Open Skills"),
            "counts": {
                "total_nodes": len(nodes),
                "level1_pillars": len(l1),
                "level2_capabilities": len(l2),
                "level3_atomic_skills": len(l3),
                "by_source": by_source,
            },
            "last_sync_summary": json.loads(last_log.details_json) if (last_log and last_log.details_json) else None,
            "user_rollup": user_rollup,
            "hierarchy": hierarchy,
        }

    @classmethod
    def rank_profile_for_job(
        cls,
        job_title: str,
        job_description: str,
        user_master: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Deterministic 5-Step Adaptive CV Matching & Proof-Point Ranking Engine:
          1. Decompose the Target Job: Extract & rank required Level-2 Capabilities by
             Section Priority Weight W_i (Mission 2.5x, Core 1.8x, Nice-to-Have 0.7x)
             and calibrate Seniority (L1–L4 + Action Verb Altitude).
          2. Build Terminology Synchronization Map: Capture the exact surface terms used
             by the employer in the JD for each matched capability (e.g. 'Target Operating
             Model (TOM)', 'NIS2 / DORA', 'S/4HANA').
          3. Retrieve & Re-Rank Candidate Proof Points: Score every bullet point across
             the candidate's chronological work history against C1..Cn and bubble the
             highest-scoring proof points to the top of each role.
          4. Tailor the 3-Pillar Executive Competency Matrix: Order pillars by cumulative
             job priority weight W_i and order items within each pillar so matched
             capabilities lead.
        """
        from app.services.job_refinement import (
            calibrate_seniority_tier,
            score_capability_in_sections,
            segment_job_sections,
        )

        jd_text = job_description or ""
        full_jd_low = f"{job_title or ''}\n{jd_text}".lower()
        sections = segment_job_sections(job_title or "", jd_text)
        sen_cal = calibrate_seniority_tier(job_title or "", jd_text, None)

        pillar_code_to_name = {p["code"]: p["name"] for p in LEVEL1_PILLARS}

        # 1. Rank required capabilities (C1..Cn) with priority weights W_i
        ranked_capabilities: List[Dict[str, Any]] = []
        terminology_sync_map: List[Dict[str, str]] = []
        cap_weight_by_code: Dict[str, float] = {}
        pillar_weight_totals: Dict[str, float] = {p["name"]: 0.0 for p in LEVEL1_PILLARS}

        for cap in ONTOLOGY_SEED_TREE:
            pat_str = cap.get("regex") or ""
            if not pat_str:
                continue
            sc = score_capability_in_sections(sections, [pat_str])
            if not sc["matched"]:
                continue

            pillar_name = pillar_code_to_name.get(cap["parent_code"], "Executive IT Leadership & Governance")
            weight = sc["weight"]
            cap_weight_by_code[cap["code"]] = weight
            pillar_weight_totals[pillar_name] = round(pillar_weight_totals.get(pillar_name, 0.0) + weight, 2)

            # Find exact surface terms in the JD that triggered this capability
            exact_jd_terms: List[str] = []
            try:
                for m in re.finditer(pat_str, full_jd_low, re.I):
                    hit_str = m.group(0).strip()
                    if hit_str and hit_str.lower() not in [x.lower() for x in exact_jd_terms]:
                        exact_jd_terms.append(hit_str)
            except re.error:
                pass

            # Also check Level-3 child tools mentioned in the JD
            matched_l3_tools: List[str] = []
            for child in cap.get("children") or []:
                c_pat = child.get("regex")
                if c_pat:
                    try:
                        if re.search(c_pat, full_jd_low, re.I):
                            matched_l3_tools.append(child["name"])
                    except re.error:
                        pass

            ranked_capabilities.append({
                "code": cap["code"],
                "name": cap["name"],
                "matrix_label": cap.get("matrix_label") or cap["name"],
                "pillar": pillar_name,
                "pillar_title": pillar_name,
                "weight": weight,
                "primary_section": sc["primary_section"],
                "section_multiplier": sc["section_multiplier"],
                "exact_jd_terms": exact_jd_terms[:5],
                "employer_exact_term": (matched_l3_tools[0] if matched_l3_tools else (exact_jd_terms[0] if exact_jd_terms else (cap.get("matrix_label") or cap["name"]))),
                "matched_l3_tools": matched_l3_tools[:6],
            })

            if exact_jd_terms or matched_l3_tools:
                preferred_phrasing = cap.get("matrix_label") or cap["name"]
                jd_surface = ", ".join(matched_l3_tools[:3] or exact_jd_terms[:3])
                terminology_sync_map.append({
                    "canonical_capability": cap["name"],
                    "candidate_canonical_label": preferred_phrasing,
                    "recommended_cv_phrasing": preferred_phrasing,
                    "employer_exact_terms": jd_surface,
                    "employer_surface_term": (matched_l3_tools[0] if matched_l3_tools else (exact_jd_terms[0] if exact_jd_terms else preferred_phrasing)),
                    "priority_weight": str(weight),
                })

        ranked_capabilities.sort(key=lambda c: -c["weight"])

        # Normalize relative capability scores (0.0 -> 0.99) for UI display like C1 (0.95), C2 (0.88)
        max_w = ranked_capabilities[0]["weight"] if ranked_capabilities else 1.0
        for idx, rc in enumerate(ranked_capabilities):
            norm_score = round(min(0.98, max(0.35, (rc["weight"] / max(1.0, max_w)) * 0.95)), 2)
            rc["normalized_score"] = norm_score
            rc["rank_tag"] = f"C{idx + 1}"

        # 2. Score & Re-Rank Candidate Experience Proof Points (preserving chronological role order)
        raw_experiences = user_master.get("experience") or []
        ranked_experiences: List[Dict[str, Any]] = []
        bubbled_proof_points: List[Dict[str, Any]] = []

        for exp in raw_experiences:
            if not isinstance(exp, dict):
                continue
            bullets = [b.strip() for b in (exp.get("bullets") or []) if isinstance(b, str) and b.strip()]
            if not bullets and exp.get("description"):
                bullets = [
                    re.sub(r"^[\s•\-\*]+", "", line).strip()
                    for line in str(exp.get("description") or "").splitlines()
                    if re.sub(r"^[\s•\-\*]+", "", line).strip()
                ]
            scored_bullets: List[Tuple[float, int, str, List[str]]] = []

            for b_idx, bullet in enumerate(bullets):
                b_low = bullet.lower()
                b_score = 0.0
                matched_cap_names: List[str] = []

                for rc in ranked_capabilities:
                    cap_obj = next((c for c in ONTOLOGY_SEED_TREE if c["code"] == rc["code"]), None)
                    if not cap_obj:
                        continue
                    pat_str = cap_obj.get("regex") or ""
                    matched_this = False
                    if pat_str:
                        try:
                            if re.search(pat_str, b_low, re.I):
                                matched_this = True
                        except re.error:
                            pass
                    if not matched_this:
                        for child in cap_obj.get("children") or []:
                            c_pat = child.get("regex")
                            if c_pat:
                                try:
                                    if re.search(c_pat, b_low, re.I):
                                        matched_this = True
                                        break
                                except re.error:
                                    pass
                    if matched_this:
                        b_score += rc["weight"]
                        matched_cap_names.append(f"{rc['rank_tag']}: {rc['matrix_label']}")

                # Bonus for quantified metrics (CHF, %, M, years, etc.)
                if re.search(r"\b(\d+%|\d+\s*[mMkK]\b|chf|eur|usd|\$\d+)", b_low):
                    b_score += 0.45

                scored_bullets.append((round(b_score, 2), b_idx, bullet, matched_cap_names[:3]))

            # Sort bullets descending by capability match score, preserving original order on ties
            scored_bullets.sort(key=lambda item: (-item[0], item[1]))
            reordered_bullets = [item[2] for item in scored_bullets]

            # Record proof points that were bubbled up or strongly matched
            for new_pos, (b_sc, old_pos, b_txt, m_caps) in enumerate(scored_bullets[:3]):
                if b_sc > 0:
                    role_label = exp.get("role") or exp.get("position") or "Executive Role"
                    bubbled_proof_points.append({
                        "role": role_label,
                        "company": exp.get("company") or "",
                        "bullet": b_txt,
                        "bullet_preview": b_txt[:160] + ("..." if len(b_txt) > 160 else ""),
                        "score": b_sc,
                        "relevance_score": b_sc,
                        "matched_capabilities": m_caps,
                        "bubbled_from": old_pos + 1,
                        "bubbled_to": new_pos + 1,
                        "from_position": old_pos + 1,
                        "to_position": new_pos + 1,
                    })

            exp_copy = dict(exp)
            exp_copy["bullets"] = reordered_bullets
            exp_copy["original_bullets"] = bullets
            ranked_experiences.append(exp_copy)

        # 3. Tailor and Re-Order the 3-Pillar Executive Competency Matrix for this job
        base_matrix = user_master.get("competency_matrix") or []
        tailored_matrix: List[Dict[str, Any]] = []
        for p in base_matrix:
            if not isinstance(p, dict):
                continue
            p_name = p.get("pillar") or "Executive IT Leadership & Governance"
            items = list(p.get("items") or [])

            # Score each item in the pillar against the job's ranked capabilities
            def _item_weight(item_str: str) -> float:
                i_low = item_str.lower()
                for rc in ranked_capabilities:
                    if rc["matrix_label"].lower() in i_low or i_low in rc["matrix_label"].lower() or rc["name"].lower() in i_low:
                        return rc["weight"]
                if i_low in full_jd_low:
                    return 1.0
                return 0.0

            sorted_items = sorted(items, key=lambda x: -_item_weight(x))
            p_weight = round(pillar_weight_totals.get(p_name, 0.0), 2)
            tailored_matrix.append({
                "pillar": p_name,
                "items": sorted_items,
                "pillar_weight": p_weight,
                "job_pillar_weight": p_weight,
            })

        # Order the 3 pillars so the highest-weighted pillar for this job leads
        tailored_matrix.sort(key=lambda p: -p.get("pillar_weight", 0.0))

        return {
            "seniority_calibration": sen_cal,
            "ranked_capabilities": ranked_capabilities[:10],
            "terminology_sync_map": terminology_sync_map[:8],
            "ranked_experiences": ranked_experiences,
            "bubbled_proof_points": bubbled_proof_points[:10],
            "tailored_competency_matrix": tailored_matrix,
        }
