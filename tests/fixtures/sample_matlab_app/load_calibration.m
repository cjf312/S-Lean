function calib = load_calibration(path)
%LOAD_CALIBRATION Load the calibration factor, falling back to 1.
calib = 1;
try
    s = load(path);
    calib = s.calib;
catch
end
end
