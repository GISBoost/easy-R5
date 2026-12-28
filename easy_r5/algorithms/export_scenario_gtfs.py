"""ExportScenarioGtfs: save a scenario as a before and an after set of GTFS feeds (#12).

All the GTFS work is in ``core/scenario_gtfs.py``; this class only reads parameters.
"""

from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import QCoreApplication
from qgis.core import (
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingOutputString,
    QgsProcessingParameterFile,
    QgsProcessingParameterFolderDestination,
)

from ..core import scenario, scenario_gtfs, settings


class ExportScenarioGtfs(QgsProcessingAlgorithm):
    SCENARIO = "SCENARIO"
    GTFS_FOLDER = "GTFS_FOLDER"
    OUTPUT_FOLDER = "OUTPUT_FOLDER"
    BEFORE_FOLDER = "BEFORE_FOLDER"
    AFTER_FOLDER = "AFTER_FOLDER"

    def tr(self, string: str) -> str:
        return QCoreApplication.translate("ExportScenarioGtfs", string)

    def name(self) -> str:
        return "exportscenariogtfs"

    def displayName(self) -> str:  # noqa: N802
        return self.tr("Export scenario to GTFS")

    def group(self) -> str:
        return self.tr("Scenarios")

    def groupId(self) -> str:  # noqa: N802
        return "scenarios"

    def createInstance(self):  # noqa: N802
        return ExportScenarioGtfs()

    def shortHelpString(self) -> str:  # noqa: N802
        return self.tr(
            "Saves a scenario as GTFS, so other tools (and other people) can use it.\n\n"
            "Writes two folders into OUTPUT_FOLDER: 'before' holds copies of the input feeds, "
            "'after' holds the same feeds with the scenario applied. New lines go into a separate "
            "feed, easy_r5_scenario.zip. Either folder can be given to Build R5 network as it "
            "is; both must be empty before the run.\n\n"
            "SCENARIO is a file written by Build scenario. GTFS_FOLDER is the folder you build "
            "the network from (every .zip inside is used).\n\n"
            "New lines are frequency-based (frequencies.txt) and run every day within the date "
            "range of the input feeds. Removed routes lose their trips. A new speed rescales ride "
            "times and keeps dwell times. A new headway adds one frequency trip per direction on "
            "the busiest variant and removes the route's trips that start inside the window.\n\n"
            "Hand-written scenarios with other R5 modification types cannot be exported."
        )

    def initAlgorithm(self, config=None):  # noqa: N802
        self.addParameter(QgsProcessingParameterFile(
            self.SCENARIO, self.tr("Scenario file"),
            behavior=QgsProcessingParameterFile.Behavior.File, extension="json"))
        self.addParameter(QgsProcessingParameterFile(
            self.GTFS_FOLDER, self.tr("Folder of GTFS feeds (every .zip inside is used)"),
            behavior=QgsProcessingParameterFile.Behavior.Folder,
            defaultValue=settings.get("last_gtfs_folder", "") or None))
        self.addParameter(QgsProcessingParameterFolderDestination(
            self.OUTPUT_FOLDER, self.tr("Output folder (gets before/ and after/)")))
        self.addOutput(QgsProcessingOutputString(self.BEFORE_FOLDER, self.tr("Before folder")))
        self.addOutput(QgsProcessingOutputString(self.AFTER_FOLDER, self.tr("After folder")))

    def processAlgorithm(self, parameters, context, feedback):  # noqa: N802
        scenario_path = self.parameterAsFile(parameters, self.SCENARIO, context)
        gtfs_folder = Path(self.parameterAsFile(parameters, self.GTFS_FOLDER, context))
        out_dir = self.parameterAsString(parameters, self.OUTPUT_FOLDER, context)
        gtfs_paths = sorted(gtfs_folder.glob("*.zip"))
        if not gtfs_paths:
            raise QgsProcessingException(
                self.tr("No .zip GTFS feeds in folder: {}").format(gtfs_folder))
        try:
            result = scenario_gtfs.export_scenario(
                scenario.load_scenario(scenario_path), gtfs_paths, out_dir,
                info=feedback.pushInfo, warn=feedback.pushWarning)
        except (scenario.ScenarioError, scenario_gtfs.ExportError) as exc:
            raise QgsProcessingException(str(exc))
        feedback.pushInfo(self.tr("Wrote {n} feed(s) to {p}").format(
            n=len(result["feeds"]), p=result["after"]))
        return {
            self.OUTPUT_FOLDER: out_dir,
            self.BEFORE_FOLDER: str(result["before"]),
            self.AFTER_FOLDER: str(result["after"]),
        }
