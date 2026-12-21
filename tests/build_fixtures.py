"""(Re)build binary fixtures. Currently: tests/fixtures/sample_matlab_app/AcqApp.mlapp

A real App Designer .mlapp is an OPC (zip) package; the code lives in
matlab/document.xml as WordprocessingML text runs.  This script writes the same
structure ([Content_Types].xml, _rels/.rels, metadata/*, matlab/document.xml,
appdesigner/appModel.mat placeholder) so S-Lean's unzip-and-parse path is exercised.

Run:  python tests/build_fixtures.py
"""
from __future__ import annotations

import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

HERE = Path(__file__).resolve().parent
MLAPP = HERE / "fixtures" / "sample_matlab_app" / "AcqApp.mlapp"

APP_CODE = r"""classdef AcqApp < matlab.apps.AppBase
    % Data acquisition app (S-Lean test fixture with planted bugs)
    %   (1) ResetButton callback is empty                          -> noop_body
    %   (2) Colormap drop-down writes app.Colormap, never read      -> write_only_state
    %   (3) RunScript uses eval; Export does file IO without try   -> blind spot + unhandled fault

    % Properties that correspond to app components
    properties (Access = public)
        UIFigure            matlab.ui.Figure
        StartButton         matlab.ui.control.Button
        ExportButton        matlab.ui.control.Button
        ResetButton         matlab.ui.control.Button
        RunScriptButton     matlab.ui.control.Button
        ScriptEditField     matlab.ui.control.EditField
        SettingsFigure      matlab.ui.Figure
        ColormapLabel       matlab.ui.control.Label
        ColormapDropDown    matlab.ui.control.DropDown
        GainLabel           matlab.ui.control.Label
        GainSpinner         matlab.ui.control.Spinner
    end

    properties (Access = private)
        Data = []
        IsRunning = false
        ExportFolder = ''
        Colormap = 'gray'
        Gain = 1
        Calibration = 1
    end

    properties (Constant)
        MAX_SAMPLES = 1000
        TIMEOUT_S = 5
    end

    % Callbacks that handle component events
    methods (Access = private)

        % Code that executes after component creation
        function startupFcn(app)
            app.ExportFolder = tempdir;
            app.Calibration = load_calibration(fullfile(app.ExportFolder, 'calib.mat'));
        end

        % Button pushed function: StartButton
        function StartButtonPushed(app, event)
            if app.IsRunning
                return;
            end
            app.IsRunning = true;
            raw = rand(1, app.MAX_SAMPLES);
            app.Data = process_frame(raw, app.Gain, app.Calibration);
            app.IsRunning = false;
        end

        % Button pushed function: ExportButton
        function ExportButtonPushed(app, event)
            fid = fopen(fullfile(app.ExportFolder, 'result.csv'), 'w');
            fprintf(fid, '%f\n', app.Data);
            fclose(fid);
        end

        % Button pushed function: ResetButton
        function ResetButtonPushed(app, event)
            % TODO: clear buffers and reset the plot
        end

        % Button pushed function: RunScriptButton
        function RunScriptButtonPushed(app, event)
            cmd = app.ScriptEditField.Value;
            eval(cmd);
        end

        % Value changed function: ColormapDropDown
        function ColormapDropDownValueChanged(app, event)
            app.Colormap = app.ColormapDropDown.Value;
        end

        % Value changed function: GainSpinner
        function GainSpinnerValueChanged(app, event)
            app.Gain = app.GainSpinner.Value;
        end
    end

    % Component initialization
    methods (Access = private)

        % Create UIFigure and components
        function createComponents(app)

            % Create UIFigure and hide until all components are created
            app.UIFigure = uifigure('Visible', 'off');
            app.UIFigure.Position = [100 100 640 400];
            app.UIFigure.Name = '数据采集';

            % Create StartButton
            app.StartButton = uibutton(app.UIFigure, 'push');
            app.StartButton.ButtonPushedFcn = createCallbackFcn(app, @StartButtonPushed, true);
            app.StartButton.Position = [30 340 120 30];
            app.StartButton.Text = '开始采集';

            % Create ExportButton
            app.ExportButton = uibutton(app.UIFigure, 'push');
            app.ExportButton.ButtonPushedFcn = createCallbackFcn(app, @ExportButtonPushed, true);
            app.ExportButton.Position = [170 340 120 30];
            app.ExportButton.Text = '导出结果';

            % Create ResetButton
            app.ResetButton = uibutton(app.UIFigure, 'push');
            app.ResetButton.ButtonPushedFcn = createCallbackFcn(app, @ResetButtonPushed, true);
            app.ResetButton.Position = [310 340 120 30];
            app.ResetButton.Text = '复位';

            % Create RunScriptButton
            app.RunScriptButton = uibutton(app.UIFigure, 'push');
            app.RunScriptButton.ButtonPushedFcn = createCallbackFcn(app, @RunScriptButtonPushed, true);
            app.RunScriptButton.Position = [30 60 120 30];
            app.RunScriptButton.Text = '运行脚本';

            % Create ScriptEditField
            app.ScriptEditField = uieditfield(app.UIFigure, 'text');
            app.ScriptEditField.Position = [170 60 300 30];
            app.ScriptEditField.Placeholder = '脚本命令';

            % Show the figure after all components are created
            app.UIFigure.Visible = 'on';

            % Create SettingsFigure
            app.SettingsFigure = uifigure('Visible', 'off');
            app.SettingsFigure.Position = [200 200 360 200];
            app.SettingsFigure.Name = '采集设置';

            % Create ColormapLabel
            app.ColormapLabel = uilabel(app.SettingsFigure);
            app.ColormapLabel.Position = [20 130 90 24];
            app.ColormapLabel.Text = '色彩映射';

            % Create ColormapDropDown
            app.ColormapDropDown = uidropdown(app.SettingsFigure);
            app.ColormapDropDown.Items = {'gray', 'jet', 'parula'};
            app.ColormapDropDown.ValueChangedFcn = createCallbackFcn(app, @ColormapDropDownValueChanged, true);
            app.ColormapDropDown.Position = [120 130 150 24];

            % Create GainLabel
            app.GainLabel = uilabel(app.SettingsFigure);
            app.GainLabel.Position = [20 80 90 24];
            app.GainLabel.Text = '增益';

            % Create GainSpinner
            app.GainSpinner = uispinner(app.SettingsFigure);
            app.GainSpinner.ValueChangedFcn = createCallbackFcn(app, @GainSpinnerValueChanged, true);
            app.GainSpinner.Position = [120 80 150 24];
        end
    end

    % App creation and deletion
    methods (Access = public)

        % Construct app
        function app = AcqApp

            % Create UIFigure and components
            createComponents(app)

            % Register the app with App Designer
            registerApp(app, app.UIFigure)

            % Execute the startup function
            runStartupFcn(app, @startupFcn)

            if nargout == 0
                clear app
            end
        end

        % Code that executes before app deletion
        function delete(app)

            % Delete UIFigure when app is deleted
            delete(app.UIFigure)
        end
    end
end
"""

CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="mat" ContentType="application/vnd.mathworks.matlab.appDesigner.appModel+mat"/>
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/vnd.mathworks.matlab.code.document+xml;plaincode=true"/>
<Override ContentType="application/vnd.openxmlformats-package.core-properties+xml" PartName="/metadata/coreProperties.xml"/>
<Override ContentType="application/vnd.mathworks.package.coreProperties+xml" PartName="/metadata/mwcoreProperties.xml"/>
<Override ContentType="application/vnd.mathworks.package.appMetadata+xml" PartName="/metadata/appMetadata.xml"/>
</Types>"""

RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Target="matlab/document.xml" Type="http://schemas.mathworks.com/matlab/code/2013/relationships/document"/>
<Relationship Id="rId2" Target="metadata/coreProperties.xml" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties"/>
<Relationship Id="rId3" Target="metadata/appMetadata.xml" Type="http://schemas.mathworks.com/appDesigner/app/2014/relationships/appMetadata"/>
<Relationship Id="rId4" Target="appdesigner/appModel.mat" Type="http://schemas.mathworks.com/appDesigner/app/2014/relationships/appModel"/>
</Relationships>"""

CORE = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">
<dc:title>AcqApp</dc:title></cp:coreProperties>"""

APPMETA = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<appMetadata xmlns="http://schemas.mathworks.com/appDesigner/app/2017/appMetadata"><name>AcqApp</name><minimumSupportedMATLABRelease>R2019b</minimumSupportedMATLABRelease></appMetadata>"""


def document_xml(code: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8" standalone="no" ?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            '<w:p><w:pPr><w:pStyle w:val="code"/></w:pPr><w:r><w:t>'
            f"{escape(code)}</w:t></w:r></w:p></w:body></w:document>")


def build_mlapp(path: Path = MLAPP) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", CONTENT_TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr("metadata/coreProperties.xml", CORE)
        z.writestr("metadata/appMetadata.xml", APPMETA)
        z.writestr("matlab/document.xml", document_xml(APP_CODE))
        # MAT-file v5 header placeholder (component model is re-derived from createComponents)
        z.writestr("appdesigner/appModel.mat", b"MATLAB 5.0 MAT-file, Platform: PCWIN64, Created by: S-Lean fixture".ljust(128, b" "))
    return path


if __name__ == "__main__":
    print(build_mlapp())
